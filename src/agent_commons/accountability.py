"""Portable controller attestations with independently verified evidence."""

import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, ConfigDict, Field

from agent_commons.authority import Digest, ExecutionAuthority
from agent_commons.capability_evidence import verify_capability
from agent_commons.collaboration import _canonical, _unique_object
from agent_commons.identity_crypto import verify_identity_signature
from agent_commons.lineage_protocol import (
    LineageTransition,
    PortableIdentityLineage,
    RecoveryPolicyEvidence,
    bound_evidence_lineage,
    verify_lineage,
)
from agent_commons.peer_protocol import Root
from agent_commons.receipts import (
    ReceiptContext,
    SignedExecutionReceipt,
    verify_execution_receipt,
    verify_receipt_attribution,
    verify_receipt_authority,
)
from agent_commons.trust_protocol import (
    MAX_IMPORT_BYTES,
    CapabilityImport,
    EvidenceSummary,
    ReceiptImport,
    TrustModel,
    TrustTarget,
    Version,
)

MAX_BUNDLE_BYTES = 256 * 1024
MAX_ITEMS = 16
CLOCK_SKEW = timedelta(minutes=5)
PRIVATE_MATERIAL = re.compile(
    rb"(?<![A-Za-z0-9_-])(?:ac|aci|a2a|a2c|a2s)_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


class BundleRecoveryPolicy(RecoveryPolicyEvidence):
    model_config = ConfigDict(extra="forbid")


class BundleTransition(LineageTransition):
    model_config = ConfigDict(extra="forbid")


class BundleLineage(PortableIdentityLineage):
    model_config = ConfigDict(extra="forbid")

    recovery_policy: BundleRecoveryPolicy | None = None
    recovery_policies: list[BundleRecoveryPolicy] = Field(default_factory=list, max_length=64)
    transitions: list[BundleTransition] = Field(max_length=64)


class CapabilityProof(CapabilityImport):
    lineage: BundleLineage


class ReceiptProof(TrustModel):
    version: Version
    kind: Literal["receipt"]
    signed: SignedExecutionReceipt
    lineage: BundleLineage
    authority: ExecutionAuthority


Proof = Annotated[CapabilityProof | ReceiptProof, Field(discriminator="kind")]


class SummaryAssertion(TrustModel):
    kind: Literal["summary"]
    source_id: UUID
    source_digest: Digest
    summary: EvidenceSummary


class EvaluationAssertion(TrustTarget):
    kind: Literal["evaluation"]
    evaluation_version: Version
    evaluated_at: AwareDatetime
    status: Literal["verified", "unverified", "failed", "indeterminate"]
    policy_sha256: Digest | None


BundleItem = Annotated[
    CapabilityProof | ReceiptProof | SummaryAssertion | EvaluationAssertion,
    Field(discriminator="kind"),
]


class ExportSelection(TrustModel):
    proofs: list[Proof] = Field(default_factory=list, max_length=MAX_ITEMS)
    summary_ids: list[UUID] = Field(default_factory=list, max_length=MAX_ITEMS)
    evaluation_targets: list[TrustTarget] = Field(default_factory=list, max_length=MAX_ITEMS)


class BundleManifest(TrustModel):
    format: Literal["agent-commons-accountability"]
    version: Version
    bundle_id: UUID
    exporter_root: Root
    controller: str = Field(min_length=2, max_length=128)
    identity_sequence: int = Field(strict=True, ge=0, le=2**31 - 1)
    exported_at: AwareDatetime
    lineage_sha256: Digest
    evidence_sha256: list[Digest] = Field(min_length=1, max_length=MAX_ITEMS)

    def signing_payload(self) -> str:
        return "agent-commons/accountability-manifest/v1\n" + _canonical(
            self.model_dump(mode="json")
        ).decode("utf-8")


class AccountabilityBundle(TrustModel):
    manifest: BundleManifest
    lineage: BundleLineage
    evidence: list[BundleItem] = Field(min_length=1, max_length=MAX_ITEMS)
    signature_multibase: str = Field(pattern=r"^z[1-9A-HJ-NP-Za-km-z]{1,96}$")


class VerificationContext(TrustModel):
    expected_exporter: Root | None = None
    latest_exporter_lineage: BundleLineage | None = None
    receipts: dict[Digest, ReceiptContext] = Field(default_factory=dict, max_length=MAX_ITEMS)
    max_receipt_age_seconds: int | None = Field(default=None, strict=True, ge=1, le=30 * 86400)


def _bound_depth(value, depth: int) -> None:
    if depth > 32:
        raise ValueError("Accountability JSON exceeds nesting limit")
    if isinstance(value, dict):
        for child in value.values():
            _bound_depth(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _bound_depth(child, depth + 1)


def parse_accountability_json(raw: bytes, model: type[TrustModel]) -> TrustModel:
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("Accountability JSON exceeds size limit")
    try:
        document = json.loads(raw, object_pairs_hook=_unique_object)
        _bound_depth(document, 0)
        return model.model_validate(document)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid accountability JSON") from None


def accountability_digest(value) -> str:
    return sha256(b"agent-commons/accountability-evidence/v1\n" + _canonical(value)).hexdigest()


def _item_digest(item: BundleItem) -> str:
    return accountability_digest(item.model_dump(mode="json"))


def _key_at(lineage: PortableIdentityLineage, sequence: int) -> str | None:
    if sequence == 0:
        return lineage.root_public_key_multibase
    return next(
        (
            item.new_public_key_multibase
            for item in lineage.transitions
            if item.sequence == sequence
        ),
        None,
    )


def make_manifest(
    lineage: BundleLineage, items: list[BundleItem], *, now: datetime
) -> BundleManifest:
    bound_evidence_lineage(lineage)
    verified = verify_lineage(lineage)
    return BundleManifest(
        format="agent-commons-accountability",
        version=1,
        bundle_id=uuid4(),
        exporter_root=verified.root_fingerprint,
        controller=verified.current_public_key_multibase,
        identity_sequence=verified.sequence,
        exported_at=now.astimezone(UTC),
        lineage_sha256=accountability_digest(lineage.model_dump(mode="json")),
        evidence_sha256=[_item_digest(item) for item in items],
    )


def _verify_item(
    item: BundleItem,
    expected: ReceiptContext | None,
    now: datetime,
    max_receipt_age_seconds: int | None,
) -> dict:
    if isinstance(item, (SummaryAssertion, EvaluationAssertion)):
        return {"verification": "exporter_assertion", "context": "not_applicable"}
    bound_evidence_lineage(item.lineage)
    if isinstance(item, CapabilityProof):
        claim = item.signed.declaration
        endpoint = item.endpoint.authorization
        # Verify the original claim at a time inside the signed window, then
        # assess its present freshness separately.
        issued = datetime.fromtimestamp(claim.issued_at, UTC)
        item.endpoint.verify(
            root=claim.subject_root,
            controller=claim.issuer.public_key_multibase,
            identity_sequence=claim.issuer.identity_sequence,
            card_url=endpoint.card_url,
            a2a_url=endpoint.a2a_url,
            transport=endpoint.transport,
            now=issued,
        )
        result = verify_capability(
            item.signed,
            item.lineage,
            endpoint,
            now=issued,
            allow_historical=True,
        )
        expired = claim.expires_at <= now.timestamp() or endpoint.expires_at <= now.timestamp()
        freshness = "expired" if expired else ("future" if issued > now + CLOCK_SKEW else "valid")
        return {
            "verification": "verified",
            "context": "not_applicable",
            "freshness": freshness,
            "historical": result.status == "historical_signature",
            "issuer": claim.issuer.root,
            "subject": claim.subject_root,
            "skill": claim.skill,
        }
    receipt = item.signed.receipt
    historical = verify_receipt_attribution(item.signed, item.lineage)
    verify_receipt_authority(receipt, item.authority)
    context = "missing"
    if expected is not None:
        try:
            verify_execution_receipt(item.signed, item.lineage, expected)
            context = "matches"
        except ValueError:
            context = "mismatch"
    freshness = "no_expiry"
    if receipt.prepared_at > now + CLOCK_SKEW:
        freshness = "future"
    elif max_receipt_age_seconds is not None:
        freshness = (
            "stale"
            if now - receipt.prepared_at > timedelta(seconds=max_receipt_age_seconds)
            else "valid"
        )
    return {
        "verification": "verified",
        "context": context,
        "historical": historical,
        "authority": "descriptor_matches_signed_digest",
        "freshness": freshness,
        "issuer": receipt.executor_root,
        "subject": receipt.executor_root,
        "skill": receipt.skill,
    }


def verify_accountability_bundle(
    bundle: AccountabilityBundle,
    *,
    context: VerificationContext | None = None,
    now: datetime | None = None,
) -> dict:
    """Verify offline. Independent context is supplied outside the signed bundle."""
    context = context or VerificationContext()
    now = now or datetime.now(UTC)
    encoded = _canonical(bundle.model_dump(mode="json"))
    if (
        len(encoded) > MAX_BUNDLE_BYTES
        or len(_canonical(context.model_dump(mode="json"))) > MAX_BUNDLE_BYTES
    ):
        raise ValueError("Accountability bundle or context exceeds size limit")
    if PRIVATE_MATERIAL.search(encoded):
        raise ValueError("Accountability bundle contains recognizable private material")
    manifest = bundle.manifest
    lineage = bundle.lineage
    bound_evidence_lineage(lineage)
    verified = verify_lineage(lineage)
    digests = [_item_digest(item) for item in bundle.evidence]
    if (
        digests != manifest.evidence_sha256
        or len(set(digests)) != len(digests)
        or accountability_digest(lineage.model_dump(mode="json")) != manifest.lineage_sha256
    ):
        raise ValueError("Accountability manifest does not match its evidence")
    if (
        manifest.exported_at > now + CLOCK_SKEW
        or manifest.exporter_root != verified.root_fingerprint
        or (
            context.expected_exporter is not None
            and manifest.exporter_root != context.expected_exporter
        )
        or _key_at(lineage, manifest.identity_sequence) != manifest.controller
        or not verify_identity_signature(
            manifest.controller, manifest.signing_payload(), bundle.signature_multibase
        )
    ):
        raise ValueError("Invalid exporter lineage or signature")
    sequence = verified.sequence
    latest = context.latest_exporter_lineage
    if latest is not None:
        bound_evidence_lineage(latest)
        accepted = verify_lineage(latest)
        if (
            accepted.root_fingerprint != manifest.exporter_root
            or accepted.sequence < verified.sequence
            or _key_at(latest, manifest.identity_sequence) != manifest.controller
            or any(
                _key_at(latest, index) != _key_at(lineage, index)
                for index in range(verified.sequence + 1)
            )
        ):
            raise ValueError("Exporter lineage conflicts with independently supplied history")
        sequence = accepted.sequence
    if not set(context.receipts) <= {
        digest
        for digest, item in zip(digests, bundle.evidence, strict=True)
        if isinstance(item, ReceiptProof)
    }:
        raise ValueError("Independent context references a different bundle")
    results = []
    claims = set()
    receipt_groups = {}
    for digest, item in zip(digests, bundle.evidence, strict=True):
        try:
            result = _verify_item(
                item, context.receipts.get(digest), now, context.max_receipt_age_seconds
            )
        except (ValueError, TypeError, OverflowError, RecursionError):
            result = {
                "verification": "failed",
                "reason": "invalid_original_evidence",
                "context": "not_evaluated",
            }
        entry = {"digest": digest, "kind": item.kind, **result}
        if result["verification"] == "verified" and isinstance(
            item, (CapabilityProof, ReceiptProof)
        ):
            claim = (
                item.signed.declaration
                if isinstance(item, CapabilityProof)
                else item.signed.receipt
            )
            payload = claim.signing_payload()
            if payload in claims:
                raise ValueError("Duplicate original evidence in accountability bundle")
            claims.add(payload)
            if isinstance(item, ReceiptProof):
                for identity in (
                    ("task", claim.executor_root, claim.audience, claim.task_id),
                    ("receipt", claim.executor_root, claim.receipt_id),
                ):
                    receipt_groups.setdefault(identity, []).append(entry)
        results.append(entry)
    for group in receipt_groups.values():
        if len(group) > 1:
            for entry in group:
                entry["conflict"] = True
    return {
        "bundle_integrity": "verified",
        "bundle_id": str(manifest.bundle_id),
        "exporter_root": manifest.exporter_root,
        "exporter_attribution": "historical" if manifest.identity_sequence < sequence else "signed",
        "expected_exporter": "matched" if context.expected_exporter else "missing",
        "evidence": results,
        "current_authorization": "not_evaluated",
        "key_compromise": "unknown",
        "independent_execution_correctness": "not_established",
    }


def selected_imports(
    bundle: AccountabilityBundle,
    digests: list[str],
    context: VerificationContext,
) -> list[tuple[str, CapabilityImport | ReceiptImport]]:
    report = verify_accountability_bundle(bundle, context=context)
    by_digest = dict(zip(bundle.manifest.evidence_sha256, bundle.evidence, strict=True))
    decisions = {entry["digest"]: entry for entry in report["evidence"]}
    if (
        not 1 <= len(digests) <= MAX_ITEMS
        or len(digests) != len(set(digests))
        or not set(digests) <= by_digest.keys()
    ):
        raise ValueError("Select distinct evidence digests from this bundle")
    imports = []
    for digest in digests:
        decision = decisions[digest]
        item = by_digest[digest]
        if (
            decision["verification"] != "verified"
            or decision.get("conflict")
            or decision["freshness"] in ("future", "expired", "stale")
        ):
            raise ValueError("Selected item is not eligible for local import")
        if isinstance(item, CapabilityProof) and not decision["historical"]:
            imports.append((digest, item))
        elif isinstance(item, ReceiptProof) and decision["context"] == "matches":
            imports.append(
                (
                    digest,
                    ReceiptImport(
                        version=1,
                        kind="receipt",
                        signed=item.signed,
                        lineage=item.lineage,
                        expected=context.receipts[digest],
                    ),
                )
            )
        else:
            raise ValueError("Selected item requires eligible original evidence and context")
    if any(len(_canonical(item.model_dump(mode="json"))) > MAX_IMPORT_BYTES for _, item in imports):
        raise ValueError("Selected evidence exceeds the local import limit")
    return imports
