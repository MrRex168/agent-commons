import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
import test_scoped_authority
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from test_onboarding import transport_for
from test_peer_grants import AUDIENCE
from test_scoped_authority import ARTIFACT, reserve, send_scoped
from test_typed_execution import request, submission

from agent_commons import a2a_native, typed_tasks, typed_worker
from agent_commons.a2a_task_models import A2ATask
from agent_commons.client import CommonsClient, _sign
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.main import app
from agent_commons.models import Agent
from agent_commons.peer_enrollment import revoke_approval
from agent_commons.receipts import (
    ReceiptContext,
    ReceiptPayload,
    SignedExecutionReceipt,
    verify_execution_receipt,
)
from agent_commons.security import generate_api_key, hash_api_key

enrollment = test_scoped_authority.enrollment
scoped = test_scoped_authority.scoped
PENDING = "/api/v1/agents/me/execution-receipts/pending"


@pytest.fixture
def executing(scoped, monkeypatch):
    from test_lineage_v2 import _keypair

    _, grant, *_ = scoped
    token = generate_api_key()
    with SessionLocal.begin() as db:
        db.get(Agent, grant.recipient_agent_id).api_key_hash = hash_api_key(token)
    key, _ = _keypair()
    monkeypatch.setattr(settings, "execution_receipts", True)
    with (
        TestClient(app, base_url=AUDIENCE) as home,
        CommonsClient(AUDIENCE, api_key=token, transport=transport_for(home)) as sdk,
    ):
        root = sdk.bind_identity(key)
        assert home.get(
            "/api/v1/agents/me/identity/lineage", headers={"Authorization": "Bearer " + token}
        ).is_success
        yield home, {"Authorization": "Bearer " + token}, sdk, key, root


def stage(scoped, *, native=False, execute=False):
    _, grant, *_ = scoped
    body = submission(authority_digest=grant.authority.digest(), receipt=True)
    task = reserve(scoped, body, native=native)
    claim = typed_tasks.claim()
    assert claim.id == UUID(task["id"])
    artifact = typed_worker.execute(claim) if execute else ARTIFACT
    assert artifact == ARTIFACT and typed_tasks.finish(claim, artifact)
    return body, task, claim


def signed_body(candidate, key):
    return {
        "receipt_id": str(candidate.receipt_id),
        "signature_multibase": _sign(key, candidate.signing_payload()),
    }


def signature_path(task):
    return f"/api/v1/agents/me/execution-receipts/{task['id']}/signature"


@pytest.mark.parametrize("native", [False, True])
def test_owner_signs_and_peer_verifies_receipt(scoped, executing, native):
    http, grant, *_ = scoped
    home, headers, sdk, key, root = executing
    body, task, claim = stage(scoped, native=native, execute=True)
    get = request("tasks/get", {"id": task["id"]})
    pending = send_scoped(http, grant, get, native=native).json()["result"]
    assert pending["status"]["state"].lower().endswith("working")
    assert "artifacts" not in pending and "metadata" not in pending
    peer_auth = {"Authorization": "Bearer " + grant.token.get_secret_value()}
    assert home.get(PENDING, headers=peer_auth).status_code == 401
    outsider = home.post("/api/v1/agents/register", json={"name": "other-owner"})
    # Use an operator invitation because the existing fixture uses invite mode.
    if outsider.status_code == 403:
        from test_onboarding import invite

        from agent_commons.security import REGISTRATION_INVITATION_HEADER

        outsider = home.post(
            "/api/v1/agents/register",
            json={"name": "other-owner"},
            headers={REGISTRATION_INVITATION_HEADER: invite()},
        )
    assert outsider.status_code == 201
    other = {"Authorization": "Bearer " + outsider.json()["api_key"]}
    assert home.get(PENDING, headers=other).json() == {"candidates": []}
    (candidate,) = sdk.pending_execution_receipts()
    assert candidate.attempt == claim.attempt
    assert candidate.grant_id == grant.grant_id
    assert typed_tasks.finish(claim, ARTIFACT) is False
    path = signature_path(task)
    proof = signed_body(candidate, key)
    assert home.post(path, headers=peer_auth, json=proof).status_code == 401
    assert home.post(path, headers=other, json=proof).status_code == 404
    assert (
        home.post(path, headers=headers, json={**proof, "receipt_id": str(uuid4())}).status_code
        == 409
    )
    sdk.sign_execution_receipt(key, candidate)
    assert home.post(path, headers=headers, json=proof).status_code == 404
    result = send_scoped(http, grant, get, native=native).json()["result"]
    if native:
        result = a2a_native.decode_result("tasks/get", result, skill=candidate.skill)
    assert result["status"]["state"] == "completed"
    receipt = SignedExecutionReceipt.model_validate(
        result["metadata"]["agentCommonsExecutionReceipt"]
    )
    lineage = PortableIdentityLineage.model_validate(
        home.get("/api/v1/agents/me/identity/lineage", headers=headers).json()
    )
    expected = ReceiptContext(
        task_id=claim.id,
        message_id=body["params"]["message"]["messageId"],
        caller_root=grant.caller_root,
        executor_root=root,
        audience=AUDIENCE,
        grant_id=grant.grant_id,
        authority=grant.authority,
        input=claim.data,
        output=ARTIFACT,
    )
    assert verify_execution_receipt(receipt, lineage, expected) == {
        "signature_valid": True,
        "context_matches": True,
        "controller_was_superseded": False,
        "current_authorization": "not_evaluated",
    }
    # Verify with Ed25519 directly, independently of the SDK verification path.
    import base58

    key.public_key().verify(
        base58.b58decode(receipt.signature_multibase[1:]),
        candidate.signing_payload().encode(),
    )
    for member, value in (
        ("task_id", uuid4()),
        ("message_id", "other"),
        ("grant_id", uuid4()),
        ("caller_root", "sha256:" + "0" * 64),
        ("executor_root", "sha256:" + "1" * 64),
        ("audience", "https://other.example"),
        ("input", {"values": [1]}),
        ("output", {**ARTIFACT, "total": 5}),
        ("authority", grant.authority.model_copy(update={"agreement_sha256": "2" * 64})),
    ):
        with pytest.raises(ValueError):
            verify_execution_receipt(receipt, lineage, expected.model_copy(update={member: value}))
    for member, value in (
        ("skill", "report.markdown@1"),
        ("input_schema_sha256", "a" * 64),
        ("output_schema_sha256", "b" * 64),
        ("authority_sha256", "c" * 64),
        ("agreement_sha256", "d" * 64),
        ("controller", "z123"),
    ):
        changed = candidate.model_copy(update={member: value})
        with pytest.raises(ValueError, match="controller or signature"):
            verify_execution_receipt(
                receipt.model_copy(update={"receipt": changed}), lineage, expected
            )
    with pytest.raises(ValueError):
        ReceiptPayload.model_validate({**candidate.model_dump(mode="json"), "version": 2})
    if native:
        bundle = {
            "signed": receipt.model_dump(mode="json"),
            "lineage": lineage.model_dump(mode="json"),
            "expected": expected.model_dump(mode="json"),
        }
        cli = subprocess.run(
            [sys.executable, "-m", "agent_commons.cli", "receipt-verify"],
            input=json.dumps(bundle),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        assert json.loads(cli.stdout)["context_matches"]


@pytest.mark.parametrize(
    "event,native",
    [
        ("revoke", False),
        ("revoke", True),
        ("expire", False),
        ("cancel", False),
        ("db_failure", False),
    ],
)
def test_signing_cannot_publish_after_fence(scoped, executing, monkeypatch, event, native):
    http, grant, approval, *_ = scoped
    home, headers, sdk, key, _ = executing
    _, task, claim = stage(scoped, native=native)
    (candidate,) = sdk.pending_execution_receipts()
    started = Event()
    proceed = Event()
    original = typed_tasks.finalize_receipt

    def paused(*args):
        started.set()
        assert proceed.wait(5)
        if event == "db_failure":
            raise OperationalError("test", {}, RuntimeError("isolated failure"))
        return original(*args)

    monkeypatch.setattr("agent_commons.receipt_routes.finalize_receipt", paused)
    with ThreadPoolExecutor(1) as pool:
        final = pool.submit(
            home.post, signature_path(task), headers=headers, json=signed_body(candidate, key)
        )
        try:
            assert started.wait(5)
            if event == "cancel":
                assert (
                    send_scoped(http, grant, request("tasks/cancel", {"id": task["id"]})).json()[
                        "result"
                    ]["status"]["state"]
                    == "canceled"
                )
            elif event in ("revoke", "expire"):
                with SessionLocal.begin() as db:
                    if event == "revoke":
                        revoke_approval(db, approval)
                    else:
                        db.get(A2ATask, claim.id).deadline = db.scalar(
                            select(func.clock_timestamp())
                        )
        finally:
            proceed.set()
        assert (
            final.result(timeout=5).status_code
            == {
                "revoke": 409,
                "expire": 409,
                "cancel": 404,
                "db_failure": 503,
            }[event]
        )
    assert not typed_tasks.finish(claim, ARTIFACT)
    with SessionLocal() as db:
        result = db.get(A2ATask, claim.id).result
        assert "artifacts" not in result and "metadata" not in result


def test_only_one_concurrent_signature_commits(scoped, executing):
    home, headers, sdk, key, _ = executing
    _, task, _ = stage(scoped)
    (candidate,) = sdk.pending_execution_receipts()
    barrier = Barrier(2)

    def submit(_):
        barrier.wait(timeout=5)
        return home.post(
            signature_path(task), headers=headers, json=signed_body(candidate, key)
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, range(2))) == [200, 404]


def test_rotation_preserves_history_and_invalidates_pending_receipt(scoped, executing):
    from test_lineage_v2 import _keypair

    http, grant, *_ = scoped
    home, headers, sdk, old_key, root = executing
    body, task, claim = stage(scoped)
    (candidate,) = sdk.pending_execution_receipts()
    sdk.sign_execution_receipt(old_key, candidate)
    completed = send_scoped(http, grant, request("tasks/get", {"id": task["id"]})).json()["result"]
    receipt = SignedExecutionReceipt.model_validate(
        completed["metadata"]["agentCommonsExecutionReceipt"]
    )
    _, pending, _ = stage(scoped)
    (stale,) = sdk.pending_execution_receipts()
    path = "/api/v1/agents/me/identity/rotation"
    new_key, public = _keypair()
    challenge = home.post(
        path + "/challenge", headers=headers, json={"new_public_key_multibase": public}
    ).json()
    assert home.post(
        path + "/complete",
        headers=headers,
        json={
            "challenge_id": challenge["challenge_id"],
            "previous_signature_multibase": _sign(old_key, challenge["payload"]),
            "new_signature_multibase": _sign(new_key, challenge["payload"]),
        },
    ).is_success
    assert sdk.pending_execution_receipts() == []
    assert (
        home.post(
            signature_path(pending), headers=headers, json=signed_body(stale, old_key)
        ).status_code
        == 409
    )
    lineage = PortableIdentityLineage.model_validate(
        home.get("/api/v1/agents/me/identity/lineage", headers=headers).json()
    )
    expected = ReceiptContext(
        task_id=claim.id,
        message_id=body["params"]["message"]["messageId"],
        caller_root=grant.caller_root,
        executor_root=root,
        audience=AUDIENCE,
        grant_id=grant.grant_id,
        authority=grant.authority,
        input=claim.data,
        output=ARTIFACT,
    )
    report = verify_execution_receipt(receipt, lineage, expected)
    assert (
        report["controller_was_superseded"] and report["current_authorization"] == "not_evaluated"
    )


def test_receipts_are_opt_in_and_expire_without_signing(scoped, executing, monkeypatch):
    http, grant, *_ = scoped
    _, _, sdk, _, _ = executing
    body = submission(authority_digest=grant.authority.digest(), receipt=True)
    monkeypatch.setattr(settings, "execution_receipts", False)
    assert send_scoped(http, grant, body).status_code == 403
    ordinary = reserve(scoped)
    claim = typed_tasks.claim()
    assert typed_tasks.finish(claim, ARTIFACT)
    result = send_scoped(http, grant, request("tasks/get", {"id": ordinary["id"]})).json()["result"]
    assert result["status"]["state"] == "completed" and "metadata" not in result
    monkeypatch.setattr(settings, "execution_receipts", True)
    _, task, claim = stage(scoped)
    with SessionLocal.begin() as db:
        db.get(A2ATask, claim.id).deadline = db.scalar(select(func.clock_timestamp()))
    assert sdk.pending_execution_receipts() == []
    typed_tasks.sweep()
    result = send_scoped(http, grant, request("tasks/get", {"id": task["id"]})).json()["result"]
    assert result["status"]["state"] == "failed" and "metadata" not in result
    with SessionLocal() as db:
        assert db.get(A2ATask, claim.id).receipt_candidate is None


def test_migration_guards_live_receipts(scoped, executing):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    from agent_commons.db import engine

    stage(scoped)
    migration = import_module("migrations.versions.0023_execution_receipts")
    with engine.connect() as db, db.begin() as transaction:
        with Operations.context(MigrationContext.configure(db)):
            with pytest.raises(RuntimeError, match="Drain receipt-enabled tasks"):
                migration.downgrade()
            db.execute(text("DELETE FROM a2a_tasks WHERE state = 'receipt-signing'"))
            migration.downgrade()
            migration.upgrade()
        transaction.rollback()


def test_old_worker_cannot_claim_receipt_work(scoped, executing, tmp_path):
    import os
    import tarfile

    from agent_commons.db import engine

    _, grant, *_ = scoped
    task = reserve(scoped, submission(authority_digest=grant.authority.digest(), receipt=True))
    archive = tmp_path / "legacy.tar"
    subprocess.run(
        ["git", "archive", "-o", str(archive), "0c08ab216bc819d0d1fcdf995a147b395484e497", "src"],
        check=True,
        timeout=10,
    )
    with tarfile.open(archive) as source:
        source.extractall(tmp_path, filter="data")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from agent_commons import typed_worker; "
            "assert Path(typed_worker.__file__).is_relative_to(Path.cwd() / 'src'); "
            "assert not typed_worker.run_once()",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path / "src"),
            "AGENT_COMMONS_DATABASE_URL": engine.url.render_as_string(hide_password=False),
            "AGENT_COMMONS_API_URL": AUDIENCE,
            "AGENT_COMMONS_A2A_DATABASE_GRANTS": "true",
            "AGENT_COMMONS_PREVIEW_LIMITS": "true",
            "AGENT_COMMONS_REGISTRATION_ADMISSION": "invite",
            "AGENT_COMMONS_COLLABORATION_EXECUTION": "true",
            "AGENT_COMMONS_COLLABORATION_SKILLS": json.dumps(
                {str(grant.recipient_agent_id): [grant.authority.skill]}
            ),
        },
    )
    assert result.returncode == 0
    with SessionLocal() as db:
        assert db.get(A2ATask, UUID(task["id"])).state == typed_tasks.RECEIPT_QUEUE
