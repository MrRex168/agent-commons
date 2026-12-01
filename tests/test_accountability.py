import json
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import base58
import pytest
import test_onboarding
import test_scoped_authority
from sqlalchemy.exc import OperationalError
from test_lineage_v2 import _keypair
from test_local_trust import cache, capability, policy, receipt_bundle, register
from test_onboarding import ORIGIN, transport_for

from agent_commons import local_trust
from agent_commons.accountability import (
    MAX_BUNDLE_BYTES,
    AccountabilityBundle,
    BundleLineage,
    CapabilityProof,
    ExportSelection,
    ReceiptProof,
    VerificationContext,
    make_manifest,
    parse_accountability_json,
    selected_imports,
    verify_accountability_bundle,
)
from agent_commons.client import CommonsClient, CommonsError, _sign
from agent_commons.receipts import ReceiptContext
from agent_commons.trust_protocol import TrustPolicy, TrustTarget

server = test_onboarding.server
scoped = test_scoped_authority.scoped
enrollment = test_scoped_authority.enrollment


def owner(server, name):
    auth = register(server, name)
    client = CommonsClient(
        ORIGIN, api_key=auth["Authorization"].split()[1], transport=transport_for(server)
    )
    key, _ = _keypair()
    root = client.bind_identity(key)
    return client, key, root


def repackage(key, lineage, items, *, now=None):
    manifest = make_manifest(lineage, items, now=now or datetime.now(UTC))
    return AccountabilityBundle(
        manifest=manifest,
        lineage=lineage,
        evidence=items,
        signature_multibase=_sign(key, manifest.signing_payload()),
    )


def receipt_item(bundle):
    expected = ReceiptContext.model_validate(bundle["expected"])
    item = ReceiptProof(
        version=1,
        kind="receipt",
        signed=bundle["signed"],
        lineage=bundle["lineage"],
        authority=expected.authority,
    )
    return item, expected


def test_three_owner_export_verify_import_and_evaluate(server):
    _, original = capability()
    evidence = CapabilityProof.model_validate(original)
    alice, key, exporter = owner(server, "alice-exporter")
    carol, unrelated, _ = owner(server, "carol-importer")
    with alice, carol:
        rule = TrustPolicy.model_validate(policy(original))
        target = TrustTarget(subject=rule.subject, skill=rule.skill)
        summary_id = alice.import_trust_evidence(evidence)["id"]
        alice.configure_trust_policy(rule)
        with pytest.raises(CommonsError, match="controller"):
            alice.export_accountability(unrelated, ExportSelection(proofs=[evidence]))
        with pytest.raises(CommonsError, match="unavailable"):
            carol.export_accountability(unrelated, ExportSelection(summary_ids=[summary_id]))
        public_only = alice.export_accountability(key, ExportSelection(proofs=[evidence]))
        assert [item.kind for item in public_only.evidence] == ["capability"]
        bundle = alice.export_accountability(
            key,
            ExportSelection(
                proofs=[evidence],
                summary_ids=[summary_id],
                evaluation_targets=[target],
            ),
        )
        assert [item.kind for item in bundle.evidence] == ["capability", "summary", "evaluation"]
        assert "owner_id" not in bundle.model_dump_json()
        assert "api_key" not in bundle.model_dump_json()
        independent = VerificationContext(expected_exporter=exporter)
        report = verify_accountability_bundle(bundle, context=independent)
        assert report["bundle_integrity"] == "verified" and report["expected_exporter"] == "matched"
        assert [entry["verification"] for entry in report["evidence"]] == [
            "verified",
            "exporter_assertion",
            "exporter_assertion",
        ]
        key.public_key().verify(
            base58.b58decode(bundle.signature_multibase[1:]),
            bundle.manifest.signing_payload().encode(),
        )
        capability_digest, summary_digest, evaluation_digest = bundle.manifest.evidence_sha256
        for assertion in (summary_digest, evaluation_digest):
            with pytest.raises(ValueError, match="not eligible"):
                carol.import_accountability(
                    bundle, evidence_digests=[capability_digest, assertion], context=independent
                )
        assert carol.list_trust_evidence()["evidence"] == []
        first = carol.import_accountability(bundle, evidence_digests=[capability_digest])
        assert first == carol.import_accountability(bundle, evidence_digests=[capability_digest])
        assert first["evidence"][0]["status"] == "stored"
        assert carol.evaluate_trust(target)["reason"] == "no_policy"
        carol.configure_trust_policy(rule)
        assert carol.evaluate_trust(target)["reason"] == "lineage_unavailable"
        cache(original)
        assert carol.evaluate_trust(target)["status"] == "verified"
    offline = subprocess.run(
        [sys.executable, "-m", "agent_commons.cli", "accountability-verify"],
        input=bundle.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert json.loads(offline.stdout)["current_authorization"] == "not_evaluated"


def test_manifest_and_original_evidence_are_separately_verified(server):
    _, original = capability()
    client, key, root = owner(server, "manifest-owner")
    evidence = CapabilityProof.model_validate(original)
    with client:
        bundle = client.export_accountability(key, ExportSelection(proofs=[evidence]))
    different = CapabilityProof.model_validate(capability(counter=2)[1])
    for value in (
        {"evidence": [different]},
        {"evidence": [evidence, different]},
        {"evidence": []},
        {"manifest": bundle.manifest.model_copy(update={"bundle_id": uuid4()})},
        {"signature_multibase": _sign(_keypair()[0], bundle.manifest.signing_payload())},
    ):
        with pytest.raises(ValueError):
            verify_accountability_bundle(bundle.model_copy(update=value))
    with pytest.raises(ValueError):
        verify_accountability_bundle(
            bundle,
            context=VerificationContext(
                expected_exporter="sha256:" + "0" * 64,
            ),
        )
    forged = deepcopy(original)
    forged["signed"]["declaration"]["skill"] = "report.markdown@1"
    broken = repackage(key, bundle.lineage, [CapabilityProof.model_validate(forged)])
    report = verify_accountability_bundle(broken)
    assert report["exporter_root"] == root and report["evidence"][0]["verification"] == "failed"
    expired = verify_accountability_bundle(bundle, now=datetime.now(UTC) + timedelta(days=1))
    assert expired["evidence"][0]["freshness"] == "expired"
    with pytest.raises(ValueError, match="not eligible"):
        selected_imports(broken, broken.manifest.evidence_sha256, VerificationContext())
    manifest = bundle.manifest.model_copy(update={"version": 2})
    raw = bundle.model_copy(update={"manifest": manifest}).model_dump_json().encode()
    with pytest.raises(ValueError):
        parse_accountability_json(raw, AccountabilityBundle)
    for raw in (b" " * (MAX_BUNDLE_BYTES + 1), b'{"manifest":{},"manifest":{}}', b"{"):
        with pytest.raises(ValueError):
            parse_accountability_json(raw, AccountabilityBundle)


def test_receipt_needs_independent_context_and_checks_authority(server):
    signer, original = capability()
    receipt, expected = receipt_item(receipt_bundle(signer, original))
    client, key, _ = owner(server, "receipt-exporter")
    with client:
        bundle = client.export_accountability(key, ExportSelection(proofs=[receipt]))
    encoded = bundle.model_dump_json()
    assert "expected" not in encoded and '"values"' not in encoded and '"total"' not in encoded
    digest = bundle.manifest.evidence_sha256[0]
    assert verify_accountability_bundle(bundle)["evidence"][0]["context"] == "missing"
    valid = VerificationContext(receipts={digest: expected})
    assert (
        verify_accountability_bundle(bundle, context=valid)["evidence"][0]["context"] == "matches"
    )
    assert len(selected_imports(bundle, [digest], valid)) == 1
    for change in (
        {"grant_id": uuid4()},
        {"input": {"values": [0]}},
        {"output": {**expected.output, "total": 99}},
    ):
        mismatch = VerificationContext(receipts={digest: expected.model_copy(update=change)})
        assert (
            verify_accountability_bundle(bundle, context=mismatch)["evidence"][0]["context"]
            == "mismatch"
        )
        with pytest.raises(ValueError):
            selected_imports(bundle, [digest], mismatch)
    substituted = receipt.model_copy(
        update={"authority": receipt.authority.model_copy(update={"agreement_sha256": "1" * 64})}
    )
    bad = repackage(key, bundle.lineage, [substituted])
    assert verify_accountability_bundle(bad)["evidence"][0]["verification"] == "failed"
    claim = receipt.signed.receipt.model_copy(update={"receipt_id": uuid4()})
    other = receipt.model_copy(
        update={
            "signed": receipt.signed.model_copy(
                update={
                    "receipt": claim,
                    "signature_multibase": _sign(signer, claim.signing_payload()),
                }
            )
        }
    )
    conflict = repackage(key, bundle.lineage, [receipt, other])
    assert all(entry["conflict"] for entry in verify_accountability_bundle(conflict)["evidence"])
    with pytest.raises(ValueError, match="not eligible"):
        selected_imports(conflict, [conflict.manifest.evidence_sha256[0]], VerificationContext())


def test_partial_import_stops_on_storage_failure(server, monkeypatch):
    client, key, _ = owner(server, "partial-importer")
    proofs = [CapabilityProof.model_validate(capability(counter=n)[1]) for n in (1, 2, 3)]
    with client:
        bundle = client.export_accountability(key, ExportSelection(proofs=proofs))
        invoke = client.import_trust_evidence
        calls = 0

        def unavailable(_db):
            raise OperationalError("test", {}, RuntimeError("storage unavailable"))

        def import_with_failure(proof):
            nonlocal calls
            calls += 1
            if calls == 2:
                with monkeypatch.context() as patch:
                    patch.setattr(local_trust, "_limits", unavailable)
                    return invoke(proof)
            return invoke(proof)

        monkeypatch.setattr(client, "import_trust_evidence", import_with_failure)
        report = client.import_accountability(
            bundle, evidence_digests=bundle.manifest.evidence_sha256
        )
        assert [item["status"] for item in report["evidence"]] == [
            "stored",
            "unconfirmed",
            "not_attempted",
        ]
        assert report["evidence"][1]["http_status"] == 503
        assert len(client.list_trust_evidence()["evidence"]) == 1


def test_historical_exporter_and_receipt(server):
    from agent_commons.client import public_multikey
    from agent_commons.rotation import _rotation_payload

    signer, original = capability()
    item, expected = receipt_item(receipt_bundle(signer, original))
    lineage = BundleLineage.model_validate(original["lineage"])
    current, _ = _keypair()
    now = datetime.now(UTC)
    next_public = public_multikey(current)
    payload = _rotation_payload(
        lineage.root_fingerprint,
        lineage.current_public_key_multibase,
        next_public,
        1,
        uuid4().hex,
        now,
        now + timedelta(seconds=60),
    )
    latest = BundleLineage.model_validate(
        {
            **lineage.model_dump(mode="json"),
            "sequence": 1,
            "current_public_key_multibase": next_public,
            "transitions": [
                {
                    "type": "rotation",
                    "sequence": 1,
                    "previous_public_key_multibase": lineage.current_public_key_multibase,
                    "new_public_key_multibase": next_public,
                    "payload": payload,
                    "previous_signature_multibase": _sign(signer, payload),
                    "new_signature_multibase": _sign(current, payload),
                }
            ],
        }
    )
    bundle = repackage(signer, lineage, [item.model_copy(update={"lineage": latest})])
    digest = bundle.manifest.evidence_sha256[0]
    context = VerificationContext(
        expected_exporter=lineage.root_fingerprint,
        latest_exporter_lineage=latest,
        receipts={digest: expected},
    )
    report = verify_accountability_bundle(bundle, context=context)
    assert report["exporter_attribution"] == "historical"
    assert report["evidence"][0]["historical"] and report["evidence"][0]["context"] == "matches"
    assert report["key_compromise"] == "unknown"


def test_recognizable_secrets_and_unbounded_nesting_are_rejected(server):
    client, key, _ = owner(server, "privacy-exporter")
    _, original = capability()
    with client:
        bundle = client.export_accountability(
            key, ExportSelection(proofs=[CapabilityProof.model_validate(original)])
        )
    # A signed lineage payload must be omitted rather than silently rewritten.
    lineage = bundle.lineage.model_copy(update={"current_public_key_multibase": "ac_" + "b" * 43})
    poisoned = bundle.model_copy(update={"lineage": lineage})
    with pytest.raises(ValueError, match="recognizable private material"):
        verify_accountability_bundle(poisoned)
    with pytest.raises(ValueError, match="Invalid accountability JSON"):
        parse_accountability_json(b"[" * 33 + b"0" + b"]" * 33, ExportSelection)
    raw = json.loads(bundle.model_dump_json())
    raw["evidence"][0]["lineage"]["unexpected"] = "unknown"
    with pytest.raises(ValueError, match="Invalid accountability JSON"):
        parse_accountability_json(json.dumps(raw).encode(), AccountabilityBundle)


def test_valid_bundle_and_import_cannot_restore_a_revoked_bearer(scoped):
    from fastapi.testclient import TestClient
    from test_peer_grants import AUDIENCE
    from test_scoped_authority import send_scoped
    from test_typed_execution import submission

    from agent_commons.config import settings
    from agent_commons.db import SessionLocal
    from agent_commons.main import app
    from agent_commons.peer_enrollment import revoke_approval

    http, grant, approval, *_ = scoped
    _, original = capability()
    with TestClient(app, base_url=AUDIENCE) as core:
        auth = register(core, "bundle-owner")
        client = CommonsClient(
            settings.api_url,
            api_key=auth["Authorization"].split()[1],
            transport=transport_for(core),
        )
        key, _ = _keypair()
        with client:
            client.bind_identity(key)
            proof = CapabilityProof.model_validate(original)
            bundle = client.export_accountability(key, ExportSelection(proofs=[proof]))
            assert verify_accountability_bundle(bundle)["bundle_integrity"] == "verified"
            peer = {"Authorization": "Bearer " + grant.token.get_secret_value()}
            assert (
                core.get("/api/v1/agents/me/local-trust/evidence", headers=peer).status_code == 401
            )
            assert (
                core.post(
                    "/api/v1/agents/me/local-trust/evidence",
                    headers=peer,
                    json=proof.model_dump(mode="json"),
                ).status_code
                == 401
            )
            with SessionLocal.begin() as db:
                revoke_approval(db, approval)
            client.import_accountability(bundle, evidence_digests=bundle.manifest.evidence_sha256)
            body = submission(authority_digest=grant.authority.digest())
            assert send_scoped(http, grant, body).status_code == 401
            assert http.post("/a2a", json=body).status_code == 401
