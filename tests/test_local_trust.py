import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
import test_onboarding
import test_scoped_authority
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from test_capability_evidence import sign, vector
from test_onboarding import invite, transport_for
from test_remote_agent_resolution import _card, _proof

from agent_commons import cli, local_trust
from agent_commons.authority import inline_authority
from agent_commons.client import CommonsClient, _sign
from agent_commons.db import SessionLocal
from agent_commons.endpoint_authorization import EndpointAuthorization
from agent_commons.receipts import ReceiptPayload, receipt_data_digest
from agent_commons.remote_resolution import _store_reference
from agent_commons.security import REGISTRATION_INVITATION_HEADER
from agent_commons.trust_models import LocalEvidence
from agent_commons.trust_protocol import CapabilityImport, TrustPolicy, TrustTarget

server = test_onboarding.server
scoped = test_scoped_authority.scoped
enrollment = test_scoped_authority.enrollment
PATH = "/api/v1/agents/me/local-trust"
SKILL = "analysis.summary@1"


def register(http, name):
    response = http.post(
        "/api/v1/agents/register",
        json={"name": name},
        headers={REGISTRATION_INVITATION_HEADER: invite()},
    )
    assert response.status_code == 201
    return {"Authorization": "Bearer " + response.json()["api_key"]}


def capability(*, ago=0, counter=1):
    key, lineage, original, claim = vector()
    proof = _proof(
        key,
        lineage.model_dump(mode="json"),
        card_url=original.card_url,
        endpoint=original.a2a_url,
        issued_at=int(datetime.now(UTC).timestamp()) - ago,
        counter=counter,
    )
    location = EndpointAuthorization.model_validate(proof["authorization"])
    claim = claim.model_copy(
        update={
            "location_sha256": location.digest(),
            "issued_at": location.issued_at,
            "expires_at": location.expires_at,
        }
    )
    return key, {
        "version": 1,
        "kind": "capability",
        "lineage": lineage.model_dump(mode="json"),
        "signed": sign(key, claim).model_dump(mode="json"),
        "endpoint": proof,
    }


def cache(data):
    lineage, proof = data["lineage"], data["endpoint"]
    location = proof["authorization"]
    with SessionLocal() as db:
        return _store_reference(
            location["card_url"], _card(lineage, proof, endpoint=location["a2a_url"]), db
        ).id


def policy(data, **changes):
    root = data["lineage"]["root_fingerprint"]
    return {
        "version": 1,
        "subject": root,
        "skill": SKILL,
        "evidence_types": ["capability"],
        "accepted_issuers": [root],
        "max_age_seconds": 120,
        **changes,
    }


def configure(http, auth, rule):
    result = http.put(PATH + "/policy", headers=auth, json=rule)
    assert result.status_code == 200
    return result.json()


def evaluate(http, auth, rule):
    response = http.post(
        PATH + "/evaluate",
        headers=auth,
        json={k: rule[k] for k in ("subject", "skill")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def imported(http, auth, evidence):
    response = http.post(PATH + "/evidence", headers=auth, json=evidence)
    assert response.status_code == 200, response.text
    return response.json()


def test_policy_reevaluates_without_network(server, monkeypatch):
    from agent_commons import outbound_https

    auth = register(server, "trust-owner")
    _, evidence = capability()
    rule = policy(evidence)

    def forbidden(*args, **kwargs):
        pytest.fail("Local evaluation made an outbound request")

    monkeypatch.setattr(outbound_https, "request", forbidden)
    assert evaluate(server, auth, rule)["reason"] == "no_policy"
    configure(server, auth, rule)
    assert evaluate(server, auth, rule)["reason"] == "no_evidence"
    record = imported(server, auth, evidence)
    assert record["provenance"] == "owner_import"
    assert record["verification_at_import"] == "verified"
    assert evaluate(server, auth, rule)["reason"] == "lineage_unavailable"
    cache(evidence)
    result = evaluate(server, auth, rule)
    assert result["status"] == "verified" and result["authorization"] == "not_evaluated"
    assert result["evidence"][0]["compromise_status"] == "unknown"
    assert result["evidence"][0]["id"] == record["id"]
    assert result["evidence"][0]["policy_accepted"]
    again = evaluate(server, auth, rule)
    again.pop("evaluated_at")
    result.pop("evaluated_at")
    assert again == result
    configure(server, auth, {**rule, "accepted_issuers": ["sha256:" + "a" * 64]})
    rejected = evaluate(server, auth, rule)
    assert rejected["status"] == "unverified" and rejected["reason"] == "issuer_not_accepted"
    assert rejected["evidence"][0]["verification_at_import"] == "verified"
    for target in (
        {**rule, "subject": "sha256:" + "a" * 64},
        {**rule, "skill": "report.markdown@1"},
    ):
        configure(server, auth, target)
        assert evaluate(server, auth, target)["reason"] == "no_evidence"


@pytest.mark.parametrize(
    "damage", ["signature", "subject", "issuer", "skill", "location", "version"]
)
def test_import_rejects_tampering_without_storing(server, damage):
    auth = register(server, "reject-owner")
    _, evidence = capability()
    declaration = evidence["signed"]["declaration"]
    if damage == "signature":
        evidence["signed"]["signature_multibase"] = "z123"
    elif damage == "subject":
        declaration["subject_root"] = "sha256:" + "f" * 64
    elif damage == "issuer":
        declaration["issuer"]["root"] = "sha256:" + "f" * 64
    elif damage == "skill":
        declaration["skill"] = "report.markdown@1"
    elif damage == "location":
        evidence["endpoint"]["signature_multibase"] = "z123"
    else:
        evidence["version"] = True
    assert server.post(PATH + "/evidence", headers=auth, json=evidence).status_code == 422
    assert server.get(PATH + "/evidence", headers=auth).json()["evidence"] == []


def test_owner_isolation_caps_concurrent_dedup_and_retention(server, monkeypatch):
    auth, other = register(server, "first-owner"), register(server, "second-owner")
    _, evidence = capability()
    rule = policy(evidence)
    assert server.put(PATH + "/policy", json=rule).status_code == 401
    configure(server, auth, rule)
    gate = Barrier(2)

    def store(_):
        gate.wait(timeout=5)
        return imported(server, auth, evidence)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(store, range(2))
    assert first["id"] == second["id"] and first["retained_until"] == second["retained_until"]
    assert server.delete(PATH + "/evidence/" + first["id"], headers=other).status_code == 404
    assert server.get(PATH + "/evidence", headers=other).json()["evidence"] == []
    assert evaluate(server, other, rule)["reason"] == "no_policy"
    monkeypatch.setattr(local_trust, "POLICY_CAP", 1)
    assert (
        server.put(
            PATH + "/policy",
            headers=auth,
            json={**rule, "skill": "report.markdown@1"},
        ).status_code
        == 429
    )
    configure(server, auth, rule)
    with SessionLocal.begin() as db:
        record = db.scalar(select(LocalEvidence))
        record.retained_until = db.scalar(select(func.clock_timestamp()))
    assert server.get(PATH + "/evidence", headers=auth).json()["evidence"] == []
    monkeypatch.setattr(local_trust, "INSTANCE_CAP", 1)
    assert imported(server, other, evidence)["id"] != first["id"]
    assert server.post(PATH + "/evidence", headers=auth, json=evidence).status_code == 429
    monkeypatch.setattr(local_trust, "INSTANCE_CAP", 4096)
    monkeypatch.setattr(local_trust, "OWNER_CAP", 1)
    _, different = capability(counter=2)
    assert server.post(PATH + "/evidence", headers=other, json=different).status_code == 429
    assert server.post(PATH + "/evidence", headers=auth, content=b"x" * 98305).status_code == 413


def test_staleness_expiry_and_unavailable_database(server, monkeypatch):
    auth = register(server, "stale-owner")
    _, evidence = capability(ago=90)
    rule = policy(evidence, max_age_seconds=10)
    configure(server, auth, rule)
    cache(evidence)
    imported(server, auth, evidence)
    assert evaluate(server, auth, rule)["reason"] == "evidence_stale"
    with SessionLocal.begin() as db:
        row = db.scalar(select(LocalEvidence))
        row.summary = {**row.summary, "expires_at": datetime.now(UTC).isoformat()}
    assert evaluate(server, auth, rule)["reason"] == "evidence_expired"

    def fail(_db):
        raise OperationalError("test", {}, RuntimeError("test unavailable"))

    monkeypatch.setattr(local_trust, "_limits", fail)
    assert (
        server.post(
            PATH + "/evaluate", headers=auth, json={k: rule[k] for k in ("subject", "skill")}
        ).status_code
        == 503
    )
    assert server.post(PATH + "/evidence", headers=auth, json=evidence).status_code == 503


def receipt_bundle(key, evidence, *, task_id=None, output_total=4):
    lineage = evidence["lineage"]
    root = lineage["root_fingerprint"]
    now = datetime.now(UTC)
    authority = inline_authority(uuid4(), SKILL)
    inputs, output = (
        {"values": [2, 3, -1]},
        {
            "count": 3,
            "total": output_total,
            "minimum": -1,
            "maximum": 3,
        },
    )
    caller = "sha256:" + "8" * 64
    receipt = ReceiptPayload(
        version=1,
        receipt_id=uuid4(),
        task_id=task_id or uuid4(),
        attempt=uuid4(),
        message_id="trust-receipt",
        caller_root=caller,
        executor_root=root,
        controller=lineage["current_public_key_multibase"],
        identity_sequence=lineage["sequence"],
        audience="https://atlas.example",
        skill=SKILL,
        input_schema_sha256=authority.input_schema_sha256,
        output_schema_sha256=authority.output_schema_sha256,
        authority_sha256=authority.digest(),
        grant_id=uuid4(),
        agreement_sha256=None,
        input_sha256=receipt_data_digest(SKILL, inputs),
        output_sha256=receipt_data_digest(SKILL, output, output=True),
        outcome="completed",
        started_at=now - timedelta(seconds=1),
        prepared_at=now,
        deadline=now + timedelta(seconds=1),
    )
    expected = {
        "task_id": str(receipt.task_id),
        "message_id": receipt.message_id,
        "caller_root": caller,
        "executor_root": root,
        "audience": receipt.audience,
        "grant_id": str(receipt.grant_id),
        "authority": authority.model_dump(mode="json"),
        "input": inputs,
        "output": output,
    }
    return {
        "version": 1,
        "kind": "receipt",
        "lineage": lineage,
        "expected": expected,
        "signed": {
            "receipt": receipt.model_dump(mode="json"),
            "signature_multibase": _sign(key, receipt.signing_payload()),
        },
    }


def test_receipt_context_conflict_and_redaction(server):
    auth = register(server, "receipt-owner")
    key, evidence = capability()
    cache(evidence)
    bundle = receipt_bundle(key, evidence)
    receipt = ReceiptPayload.model_validate(bundle["signed"]["receipt"])
    criteria = {
        "audience": receipt.audience,
        "caller_root": receipt.caller_root,
        "authority_sha256": receipt.authority_sha256,
        "task_id": str(receipt.task_id),
    }
    rule = policy(evidence, evidence_types=["receipt"], receipt_context=criteria)
    configure(server, auth, rule)
    wrong = deepcopy(bundle)
    wrong["expected"]["input"] = {"values": [1]}
    assert server.post(PATH + "/evidence", headers=auth, json=wrong).status_code == 422
    record = imported(server, auth, bundle)
    assert "signed" not in record and "expected" not in record
    assert "values" not in json.dumps(record)
    assert evaluate(server, auth, rule)["status"] == "verified"
    configure(server, auth, {**rule, "receipt_context": {**criteria, "task_id": str(uuid4())}})
    assert evaluate(server, auth, rule)["reason"] == "context_mismatch"
    configure(server, auth, rule)
    conflicting = receipt.model_copy(
        update={
            "receipt_id": uuid4(),
            "output_sha256": receipt_data_digest(
                SKILL,
                {**bundle["expected"]["output"], "total": 5},
                output=True,
            ),
        }
    )
    bundle["expected"]["output"]["total"] = 5
    bundle["signed"] = {
        "receipt": conflicting.model_dump(mode="json"),
        "signature_multibase": _sign(key, conflicting.signing_payload()),
    }
    imported(server, auth, bundle)
    result = evaluate(server, auth, rule)
    assert result["status"] == "failed" and result["reason"] == "conflicting_receipts"
    assert all(not item["policy_accepted"] for item in result["evidence"])


def test_sdk_and_cli_evaluation(server, capsys, monkeypatch, tmp_path):
    auth = register(server, "cli-trust")
    _, evidence = capability()
    cache(evidence)
    rule = policy(evidence)
    origin = "http://127.0.0.1:8000"
    key = auth["Authorization"].split()[1]
    with CommonsClient(origin, api_key=key, transport=transport_for(server)) as sdk:
        sdk.import_trust_evidence(CapabilityImport.model_validate(evidence))
        sdk.configure_trust_policy(TrustPolicy.model_validate(rule))
        target = TrustTarget(subject=rule["subject"], skill=SKILL)
        assert sdk.evaluate_trust(target)["status"] == "verified"
        assert len(sdk.list_trust_evidence()["evidence"]) == 1

    auth_file = tmp_path / "account.json"
    tmp_path.chmod(0o700)
    auth_file.write_text(
        json.dumps({"origin": origin, "name": "cli-trust", "api_key": key, "state": "registered"})
    )
    auth_file.chmod(0o600)

    def transport(url, *, api_key):
        return CommonsClient(url, api_key=api_key, transport=transport_for(server))

    monkeypatch.setattr(cli, "CommonsClient", transport)
    cli.run(
        cli._parser().parse_args(
            [
                "--config",
                str(tmp_path),
                "trust-evaluate",
                rule["subject"],
                SKILL,
            ]
        )
    )
    output = capsys.readouterr().out
    assert key not in output and json.loads(output)["reason"] == "criteria_satisfied"


def test_cached_rotation_preserves_historical_receipt_attribution(server):
    from test_lineage_v2 import _keypair

    from agent_commons.rotation import _rotation_payload

    auth = register(server, "history-owner")
    key, evidence = capability()
    cache(evidence)
    bundle = receipt_bundle(key, evidence)
    receipt = ReceiptPayload.model_validate(bundle["signed"]["receipt"])
    rule = policy(
        evidence,
        evidence_types=["receipt"],
        receipt_context={
            "audience": receipt.audience,
            "caller_root": receipt.caller_root,
            "authority_sha256": receipt.authority_sha256,
        },
    )
    configure(server, auth, rule)
    imported(server, auth, bundle)
    assert evaluate(server, auth, rule)["status"] == "verified"
    current, public = _keypair()
    lineage = deepcopy(evidence["lineage"])
    previous = lineage["current_public_key_multibase"]
    now = datetime.now(UTC)
    payload = _rotation_payload(
        lineage["root_fingerprint"],
        previous,
        public,
        1,
        uuid4().hex,
        now,
        now + timedelta(seconds=60),
    )
    lineage.update(
        current_public_key_multibase=public,
        sequence=1,
        transitions=[
            {
                "type": "rotation",
                "sequence": 1,
                "previous_public_key_multibase": previous,
                "new_public_key_multibase": public,
                "payload": payload,
                "previous_signature_multibase": _sign(key, payload),
                "new_signature_multibase": _sign(current, payload),
            }
        ],
    )
    location = evidence["endpoint"]["authorization"]
    proof = _proof(
        current, lineage, card_url=location["card_url"], endpoint=location["a2a_url"], counter=2
    )
    cache({"lineage": lineage, "endpoint": proof})
    report = evaluate(server, auth, rule)
    assert report["reason"] == "historical_disallowed"
    assert report["evidence"][0]["attribution"] == "historical"
    configure(server, auth, {**rule, "allow_historical_receipts": True})
    assert evaluate(server, auth, rule)["status"] == "verified"


def test_positive_evaluation_never_authorizes_or_restores_bearer(scoped):
    from fastapi.testclient import TestClient
    from test_scoped_authority import send_scoped
    from test_typed_execution import submission

    from agent_commons.main import app
    from agent_commons.peer_enrollment import revoke_approval
    from agent_commons.remote_models import RemoteAgentReference

    http, grant, approval, _, key, reference_id = scoped
    with SessionLocal() as db:
        ref = db.get(RemoteAgentReference, reference_id)
        lineage = ref.lineage
        proof = ref.card_snapshot["capabilities"]["extensions"][0]["params"][
            "endpointAuthorization"
        ]
    _, _, _, template = vector()
    location = EndpointAuthorization.model_validate(proof["authorization"])
    claim = template.model_copy(
        update={
            "subject_root": grant.caller_root,
            "issuer": template.issuer.model_copy(
                update={
                    "root": grant.caller_root,
                    "public_key_multibase": location.controller_public_key_multibase,
                }
            ),
            "location_sha256": location.digest(),
            "issued_at": location.issued_at,
            "expires_at": location.expires_at,
        }
    )
    evidence = {
        "version": 1,
        "kind": "capability",
        "lineage": lineage,
        "endpoint": proof,
        "signed": sign(key, claim).model_dump(mode="json"),
    }
    with TestClient(app) as core:
        auth = register(core, "local-evaluator")
        rule = policy(evidence)
        configure(core, auth, rule)
        imported(core, auth, evidence)
        assert evaluate(core, auth, rule)["status"] == "verified"
        peer_auth = {"Authorization": "Bearer " + grant.token.get_secret_value()}
        assert core.put(PATH + "/policy", headers=peer_auth, json=rule).status_code == 401
        body = submission(authority_digest=grant.authority.digest())
        assert http.post("/a2a", json=body).status_code == 401
        with SessionLocal.begin() as db:
            revoke_approval(db, approval)
        assert evaluate(core, auth, rule)["status"] == "verified"
        assert send_scoped(http, grant, body).status_code == 401


def test_local_trust_migration_guards_private_records(server):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    from agent_commons.db import engine

    auth = register(server, "rollback-owner")
    _, evidence = capability()
    imported(server, auth, evidence)
    migration = import_module("migrations.versions.0024_local_trust")
    with engine.connect() as db, db.begin() as transaction:
        with Operations.context(MigrationContext.configure(db)):
            with pytest.raises(RuntimeError, match="Remove local trust records"):
                migration.downgrade()
            db.execute(text("DELETE FROM local_trust_evidence"))
            migration.downgrade()
            migration.upgrade()
        transaction.rollback()
