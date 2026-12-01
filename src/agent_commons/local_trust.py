"""Local evaluation of imported evidence. This module is not an authorization path."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent_commons.auth import get_current_agent
from agent_commons.capability_evidence import verify_capability
from agent_commons.collaboration import _unique_object
from agent_commons.db import get_db
from agent_commons.lineage_protocol import PortableIdentityLineage, verify_lineage
from agent_commons.models import Agent
from agent_commons.receipts import verify_execution_receipt
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.trust_models import LocalEvidence, LocalTrustPolicy
from agent_commons.trust_protocol import (
    MAX_IMPORT_BYTES,
    CapabilityImport,
    EvidenceImport,
    EvidenceSummary,
    TrustPolicy,
    TrustTarget,
)

router = APIRouter(prefix="/agents/me/local-trust", tags=["local-trust"])
RETENTION = timedelta(days=30)
OWNER_CAP = 128
INSTANCE_CAP = 4096
POLICY_CAP = 32
PAGE_SIZE = 25

REASONS = {
    "no_policy": "No local policy was configured for this identity and skill.",
    "no_evidence": "No retained evidence matches this identity and skill.",
    "criteria_satisfied": "The evidence meets the configured local criteria.",
    "type_not_accepted": "The policy excludes this evidence type.",
    "issuer_not_accepted": "The policy excludes this issuer.",
    "context_mismatch": "The receipt does not match the configured execution context.",
    "lineage_unavailable": "The server lacks independently accepted issuer lineage for this epoch.",
    "controller_mismatch": "The issuer key conflicts with the locally accepted lineage.",
    "historical_disallowed": "The policy requires a current controller for this evidence.",
    "location_unavailable": "The accepted endpoint authorization is unavailable or expired.",
    "location_superseded": "The declaration binds a different signed location.",
    "evidence_expired": "The declaration has expired.",
    "evidence_stale": "The evidence falls outside the configured freshness window.",
    "conflicting_receipts": "Distinct signed receipts describe the same scoped task.",
}


async def _bounded_import(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "Trust evidence exceeds size limit")
        raw.extend(chunk)
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (TypeError, ValueError, RecursionError):
        raise HTTPException(422, "Invalid trust evidence") from None


def _limits(db: Session) -> None:
    db.execute(text("SET LOCAL statement_timeout = '750ms'"))
    db.execute(text("SET LOCAL lock_timeout = '250ms'"))


def _storage_error(db: Session) -> HTTPException:
    db.rollback()
    return HTTPException(503, "Local trust storage unavailable")


def _bound_lineage(lineage: PortableIdentityLineage) -> None:
    if len(lineage.transitions) > 64 or len(lineage.recovery_policies) > 64:
        raise ValueError("Lineage exceeds trust verification limits")
    entries = [*lineage.transitions, *lineage.recovery_policies]
    if lineage.recovery_policy is not None:
        entries.append(lineage.recovery_policy)
    if any(
        len(value) > (128 if name.endswith("_multibase") else 4096)
        for entry in [lineage, *entries]
        for name, value in entry.model_dump(exclude_none=True).items()
        if name.endswith("_multibase") or name == "payload"
    ):
        raise ValueError("Lineage exceeds trust verification limits")


def _summary(raw: dict, now: datetime) -> tuple[str, dict]:
    evidence = EvidenceImport.validate_python(raw)
    lineage = evidence.lineage
    _bound_lineage(lineage)
    if isinstance(evidence, CapabilityImport):
        location = evidence.endpoint.authorization
        evidence.endpoint.verify(
            root=lineage.root_fingerprint,
            controller=lineage.current_public_key_multibase,
            identity_sequence=lineage.sequence,
            card_url=location.card_url,
            a2a_url=location.a2a_url,
            transport=location.transport,
            now=now,
        )
        result = verify_capability(evidence.signed, lineage, location, now=now)
        declaration = result.signed.declaration
        payload = declaration.signing_payload()
        summary = {
            "subject": declaration.subject_root,
            "issuer": declaration.issuer.root,
            "controller": declaration.issuer.public_key_multibase,
            "identity_sequence": declaration.issuer.identity_sequence,
            "skill": declaration.skill,
            "issued_at": datetime.fromtimestamp(declaration.issued_at, UTC).isoformat(),
            "expires_at": datetime.fromtimestamp(declaration.expires_at, UTC).isoformat(),
            "location_digest": location.digest(),
            "issuer_role": "self_declared",
        }
    else:
        verify_execution_receipt(evidence.signed, lineage, evidence.expected)
        receipt = evidence.signed.receipt
        payload = receipt.signing_payload()
        if receipt.prepared_at > now + timedelta(minutes=5):
            raise ValueError("Receipt preparation time is in the future")
        summary = {
            "subject": receipt.executor_root,
            "issuer": receipt.executor_root,
            "controller": receipt.controller,
            "identity_sequence": receipt.identity_sequence,
            "skill": receipt.skill,
            "issued_at": receipt.prepared_at.astimezone(UTC).isoformat(),
            "expires_at": None,
            "issuer_role": "execution_claim",
            "execution": {
                "audience": receipt.audience,
                "caller_root": receipt.caller_root,
                "authority_sha256": receipt.authority_sha256,
                "task_id": str(receipt.task_id),
                "receipt_id": str(receipt.receipt_id),
                "output_sha256": receipt.output_sha256,
                "outcome": receipt.outcome,
            },
        }
    digest = sha256(b"agent-commons/local-evidence/v1\n" + payload.encode("utf-8")).hexdigest()
    record = EvidenceSummary(
        **summary,
        version=1,
        kind=evidence.kind,
        provenance="owner_import",
        verification_at_import="verified",
    )
    return digest, record.model_dump(mode="json")


def _profile(item: LocalEvidence) -> dict:
    return {
        **item.summary,
        "id": item.id,
        "owner_id": item.owner_id,
        "digest": item.digest,
        "imported_at": item.imported_at,
        "retained_until": item.retained_until,
    }


@router.post("/evidence")
def import_evidence(
    response: Response,
    owner: Agent = Depends(get_current_agent),
    raw: dict = Depends(_bounded_import),
    db: Session = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(UTC)
    try:
        digest, summary = _summary(raw, now)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(422, "Trust evidence verification failed") from None
    try:
        _limits(db)
        db.execute(text("LOCK TABLE local_trust_evidence IN SHARE ROW EXCLUSIVE MODE"))
        db.execute(delete(LocalEvidence).where(LocalEvidence.retained_until <= now))
        existing = db.scalar(
            select(LocalEvidence).where(
                LocalEvidence.owner_id == owner.id, LocalEvidence.digest == digest
            )
        )
        if existing is not None:
            db.commit()
            return _profile(existing)
        counts = select(func.count()).select_from(LocalEvidence)
        if (
            db.scalar(counts) >= INSTANCE_CAP
            or db.scalar(counts.where(LocalEvidence.owner_id == owner.id)) >= OWNER_CAP
        ):
            raise HTTPException(429, "Local evidence storage is at capacity")
        record = LocalEvidence(
            id=uuid4(),
            owner_id=owner.id,
            subject=summary["subject"],
            skill=summary["skill"],
            digest=digest,
            summary=summary,
            imported_at=now,
            retained_until=now + RETENTION,
        )
        db.add(record)
        db.commit()
        return _profile(record)
    except SQLAlchemyError:
        raise _storage_error(db) from None


@router.get("/evidence")
def list_evidence(
    response: Response,
    after: UUID | None = Query(None),
    owner: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        _limits(db)
        query = select(LocalEvidence).where(
            LocalEvidence.owner_id == owner.id,
            LocalEvidence.retained_until > func.clock_timestamp(),
        )
        if after is not None:
            query = query.where(LocalEvidence.id > after)
        records = db.scalars(query.order_by(LocalEvidence.id).limit(PAGE_SIZE + 1)).all()
        return {
            "evidence": [_profile(record) for record in records[:PAGE_SIZE]],
            "next_cursor": records[PAGE_SIZE - 1].id if len(records) > PAGE_SIZE else None,
        }
    except SQLAlchemyError:
        raise _storage_error(db) from None


@router.delete("/evidence/{evidence_id}", status_code=204)
def delete_evidence(
    evidence_id: UUID,
    owner: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> Response:
    try:
        _limits(db)
        deleted = db.execute(
            delete(LocalEvidence).where(
                LocalEvidence.owner_id == owner.id, LocalEvidence.id == evidence_id
            )
        ).rowcount
        db.commit()
    except SQLAlchemyError:
        raise _storage_error(db) from None
    if not deleted:
        raise HTTPException(404, "Local evidence not found")
    return Response(status_code=204)


@router.put("/policy", response_model=TrustPolicy)
def configure_policy(
    response: Response,
    owner: Agent = Depends(get_current_agent),
    raw: dict = Depends(_bounded_import),
    db: Session = Depends(get_db),
) -> TrustPolicy:
    response.headers["Cache-Control"] = "no-store"
    try:
        policy = TrustPolicy.model_validate(raw)
    except ValueError:
        raise HTTPException(422, "Invalid local trust policy") from None
    try:
        _limits(db)
        db.get(Agent, owner.id, with_for_update=True)
        key = (owner.id, policy.subject, policy.skill)
        row = db.get(LocalTrustPolicy, key)
        if row is None:
            count = db.scalar(
                select(func.count())
                .select_from(LocalTrustPolicy)
                .where(LocalTrustPolicy.owner_id == owner.id)
            )
            if count >= POLICY_CAP:
                raise HTTPException(429, "Local policy storage is at capacity")
            row = LocalTrustPolicy(owner_id=owner.id, subject=policy.subject, skill=policy.skill)
            db.add(row)
        row.policy = policy.model_dump(mode="json")
        db.commit()
        return policy
    except SQLAlchemyError:
        raise _storage_error(db) from None


def _key_history(reference: RemoteAgentReference | None) -> dict[int, str]:
    if reference is None or not reference.identity_verified or reference.lineage is None:
        return {}
    try:
        lineage = PortableIdentityLineage.model_validate(reference.lineage)
        _bound_lineage(lineage)
        verified = verify_lineage(lineage)
        if (
            verified.root_fingerprint != reference.root_fingerprint
            or verified.sequence != reference.identity_sequence
            or verified.current_public_key_multibase != reference.current_controller_public_key
        ):
            return {}
        return {
            0: lineage.root_public_key_multibase,
            **{entry.sequence: entry.new_public_key_multibase for entry in lineage.transitions},
        }
    except (ValueError, TypeError):
        return {}


def _decision(status: str, reason: str) -> dict:
    return {"status": status, "reason": reason, "explanation": REASONS[reason]}


def _record_decision(
    record: dict,
    policy: TrustPolicy,
    reference: RemoteAgentReference | None,
    keys: dict[int, str],
    now: datetime,
) -> dict:
    if record["kind"] not in policy.evidence_types:
        return _decision("unverified", "type_not_accepted")
    if record["issuer"] not in policy.accepted_issuers:
        return _decision("unverified", "issuer_not_accepted")
    if record["kind"] == "receipt":
        criteria = policy.receipt_context
        context = record["execution"]
        if criteria is None or any(
            context[field] != value
            for field, value in criteria.model_dump(mode="json", exclude_none=True).items()
        ):
            return _decision("unverified", "context_mismatch")
    timestamp = datetime.fromisoformat(record["issued_at"])
    if record["expires_at"] and datetime.fromisoformat(record["expires_at"]) <= now:
        return _decision("unverified", "evidence_expired")
    if not timedelta(minutes=-5) <= now - timestamp <= timedelta(seconds=policy.max_age_seconds):
        return _decision("unverified", "evidence_stale")
    identity_sequence = record["identity_sequence"]
    if identity_sequence not in keys:
        return _decision("indeterminate", "lineage_unavailable")
    if record["controller"] != keys[identity_sequence]:
        return _decision("failed", "controller_mismatch")
    if identity_sequence < reference.identity_sequence:
        if record["kind"] != "receipt" or not policy.allow_historical_receipts:
            return _decision("unverified", "historical_disallowed")
    elif reference.endpoint_status(now) != "authorized":
        return _decision("indeterminate", "location_unavailable")
    if record["kind"] == "capability" and record["location_digest"] != reference.location_digest:
        return _decision("unverified", "location_superseded")
    return _decision("verified", "criteria_satisfied")


def _evaluate(rows, policy: TrustPolicy | None, reference, now: datetime) -> dict:
    if policy is None:
        return {**_decision("indeterminate", "no_policy"), "evidence": []}
    keys = _key_history(reference)
    evidence = []
    receipt_groups = {}
    for row in rows:
        item = _profile(row)
        decision = _record_decision(item, policy, reference, keys, now)
        sequence = item["identity_sequence"]
        attribution = "unknown"
        if sequence in keys and keys[sequence] == item["controller"]:
            attribution = (
                "historical" if sequence < reference.identity_sequence else "current_in_cache"
            )
        entry = {
            **item,
            **decision,
            "policy_accepted": decision["status"] == "verified",
            "attribution": attribution,
            "compromise_status": "unknown",
        }
        evidence.append(entry)
        if decision["status"] == "verified" and item["kind"] == "receipt":
            scope = item["execution"]
            receipt_groups.setdefault((scope["audience"], scope["task_id"]), []).append(entry)
    for group in receipt_groups.values():
        if len(group) > 1:
            for item in group:
                item.update(_decision("failed", "conflicting_receipts"), policy_accepted=False)
    for status in ("failed", "verified", "indeterminate", "unverified"):
        for item in evidence:
            if item["status"] == status:
                return {**_decision(status, item["reason"]), "evidence": evidence}
    return {**_decision("indeterminate", "no_evidence"), "evidence": []}


@router.post("/evaluate")
def evaluate(
    response: Response,
    owner: Agent = Depends(get_current_agent),
    raw: dict = Depends(_bounded_import),
    db: Session = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        target = TrustTarget.model_validate(raw)
    except ValueError:
        raise HTTPException(422, "Invalid local trust target") from None
    owner_id = owner.id
    # Authentication commits, then refreshes the owner in a second transaction.
    # Start a fresh snapshot so policy, evidence and issuer state are consistent.
    db.rollback()
    try:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        _limits(db)
        now = db.scalar(select(func.clock_timestamp()))
        row = db.get(LocalTrustPolicy, (owner_id, target.subject, target.skill))
        policy = TrustPolicy.model_validate(row.policy) if row else None
        reference = db.scalar(
            select(RemoteAgentReference).where(
                RemoteAgentReference.root_fingerprint == target.subject
            )
        )
        records = db.scalars(
            select(LocalEvidence)
            .where(
                LocalEvidence.owner_id == owner_id,
                LocalEvidence.subject == target.subject,
                LocalEvidence.skill == target.skill,
                LocalEvidence.retained_until > now,
            )
            .order_by(LocalEvidence.imported_at.desc(), LocalEvidence.id)
            .limit(OWNER_CAP)
        )
        return {
            **target.model_dump(),
            "policy": policy.model_dump(mode="json") if policy else None,
            "evaluation_version": 1,
            "evaluated_at": now,
            "authorization": "not_evaluated",
            **_evaluate(records, policy, reference, now),
        }
    except SQLAlchemyError:
        raise _storage_error(db) from None
