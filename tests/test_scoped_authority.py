"""Authority and transaction boundaries against real PostgreSQL."""

import json
import os
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from threading import Barrier, Event
from time import monotonic
from uuid import UUID

import pytest
import test_peer_grants
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError
from test_a2a_native import send
from test_peer_grants import AUDIENCE, _path
from test_typed_execution import SKILLS, enroll_typed, request, submission

from agent_commons import a2a_native, typed_tasks, typed_worker
from agent_commons.a2a_task_models import A2ATask
from agent_commons.authority import inline_authority
from agent_commons.client import CommonsClient, _sign
from agent_commons.config import settings
from agent_commons.db import SessionLocal, engine
from agent_commons.peer_enrollment import approve_peer, change_grant, revoke_approval
from agent_commons.peer_models import PeerApproval, PeerGrant
from agent_commons.peer_protocol import ScopedEnrollmentChallenge, ScopedIssuedGrant
from agent_commons.remote_models import RemoteAgentReference

enrollment = test_peer_grants.enrollment
BASELINE = "1ccffabf3612d9e8cd32a1158aaae96d02768d57"
SCOPES = ["message/send", "tasks/get", "tasks/cancel", "tasks/list", "a2a/1.0"]
ARTIFACT = {"count": 3, "total": 4, "minimum": -1, "maximum": 3}


def issue(http, approval, key):
    path = _path(approval, "challenge")
    response = http.post(path)
    assert response.status_code == 200
    challenge = ScopedEnrollmentChallenge.model_validate(response.json())
    token = "a2s_" + secrets.token_urlsafe(32)
    digest = sha256(token.encode()).hexdigest()
    payload = {
        "challenge_id": str(challenge.challenge_id),
        "signature_multibase": _sign(key, challenge.redemption_payload(digest)),
        "token_digest": digest,
    }
    assert (
        http.post(_path(approval, "redeem"), json={**payload, "token_digest": "0" * 64}).status_code
        == 403
    )
    result = http.post(_path(approval, "redeem"), json=payload)
    assert result.status_code == 200
    assert "token" not in result.json()
    assert token not in result.text
    assert http.post(_path(approval, "redeem"), json=payload).status_code == 403
    return ScopedIssuedGrant.model_validate({**result.json(), "token": token})


@pytest.fixture
def scoped(enrollment, monkeypatch):
    http, _, key, root, recipient, reference = enrollment
    for name, value in (
        ("a2a_native", True),
        ("collaboration_execution", True),
        ("preview_limits", True),
        ("preview_tasks_per_second", 100),
        ("preview_task_rate_per_grant", 100),
        ("preview_task_burst_per_grant", 32),
        ("collaboration_skills", {recipient: SKILLS}),
        ("scoped_authority_issuance", True),
    ):
        monkeypatch.setattr(settings, name, value)

    def approve(*, agreement=None, legacy=False):
        authority = inline_authority(recipient, SKILLS[0], agreement)
        with SessionLocal.begin() as db:
            identifier = approve_peer(
                db,
                reference_id=reference,
                expected_root=root,
                recipient=recipient,
                scopes=SCOPES,
                skills=[SKILLS[0]] if legacy else None,
                authority=None if legacy else authority,
            )
        return identifier

    approval = approve()
    return http, issue(http, approval, key), approval, approve, key, reference


def send_scoped(http, grant, body, *, native=False):
    if native:
        body = request(
            a2a_native.WIRE_METHODS[body["method"]],
            a2a_native.encode_request(body["method"], deepcopy(body["params"])),
        )
    return send(http, {"token": grant.token.get_secret_value()}, body, native=native)


def reserve(scoped, body=None, *, native=False):
    http, grant, *_ = scoped
    response = send_scoped(
        http, grant, body or submission(authority_digest=grant.authority.digest()), native=native
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]["task"] if native else response.json()["result"]


def test_exact_authority_and_cross_version_replay(scoped, monkeypatch):
    http, grant, _, approve, key, _ = scoped
    assert send_scoped(http, grant, submission()).status_code == 403
    assert (
        send_scoped(http, grant, submission(authority_digest="0" * 64), native=True).status_code
        == 403
    )
    body = submission(authority_digest=grant.authority.digest())
    ready = Barrier(2)

    def submit(native):
        ready.wait(timeout=5)
        return reserve(scoped, body, native=native)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, (False, True)))
    assert results[0]["id"] == results[1]["id"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(A2ATask)) == 1
    monkeypatch.setattr(settings, "scoped_authority_issuance", False)
    assert typed_worker.run_once()
    assert (
        send_scoped(http, grant, request("tasks/get", {"id": results[0]["id"]})).json()["result"][
            "status"
        ]["state"]
        == "completed"
    )
    monkeypatch.setattr(settings, "scoped_authority_issuance", True)
    new = issue(http, approve(agreement="a" * 64), key)
    body["params"]["message"]["parts"][0]["data"]["authority_digest"] = new.authority.digest()
    assert send_scoped(http, new, body).json()["error"]["code"] == -32010
    assert (
        send_scoped(http, new, request("tasks/get", {"id": results[0]["id"]})).json()["error"][
            "code"
        ]
        == -32001
    )
    result = send_scoped(http, new, request("tasks/list", {}), native=True).json()["result"]
    assert result["totalSize"] == 0
    assert (
        send_scoped(
            http, new, request("tasks/list", {"pageToken": results[0]["id"]}), native=True
        ).json()["error"]["code"]
        == -32602
    )


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("when", ["queued", "claimed", "running", "after_poll"])
def test_revoked_task_cannot_publish(scoped, when, native):
    _, grant, approval, *_ = scoped
    task_id = UUID(reserve(scoped, native=native)["id"])
    claim = None
    if when != "queued":
        claim = typed_tasks.claim()
        assert claim and claim.scoped
        if when in ("running", "after_poll"):
            assert typed_tasks.authorize_start(claim)
    with SessionLocal.begin() as db:
        revoke_approval(db, approval)
    if when == "queued":
        assert typed_tasks.claim() is None
    elif when == "claimed":
        assert not typed_tasks.authorize_start(claim)
    elif when == "running":
        assert not typed_tasks.current(claim)
    if claim is not None:
        assert not typed_tasks.finish(claim, ARTIFACT)
    with SessionLocal() as db:
        task = db.get(A2ATask, task_id)
        assert task.state == "rejected"
        assert task.grant_id == grant.grant_id
        assert "artifacts" not in task.result
        assert task.attempt is None and task.task_input is None


@pytest.mark.parametrize("damage", ["expiry", "controller", "schema", "storage"])
def test_terminal_authority_fails_closed(scoped, monkeypatch, damage):
    _, grant, _, _, _, reference = scoped
    task_id = UUID(reserve(scoped)["id"])
    claim = typed_tasks.claim()
    assert typed_tasks.authorize_start(claim)
    if damage == "storage":

        def unavailable(*args, **kwargs):
            raise OperationalError("query", {}, RuntimeError("isolated failure"))

        monkeypatch.setattr(typed_tasks, "_grant", unavailable)
        with pytest.raises(OperationalError):
            typed_tasks.finish(claim, ARTIFACT)
    else:
        with SessionLocal.begin() as db:
            ref = db.get(RemoteAgentReference, reference)
            if damage == "expiry":
                ref.location_expires_at = db.scalar(select(func.clock_timestamp()))
            elif damage == "controller":
                ref.identity_sequence += 1
            else:
                settings.collaboration_skills.pop(grant.recipient_agent_id)
        assert not typed_tasks.finish(claim, ARTIFACT)
    with SessionLocal() as db:
        assert "artifacts" not in db.get(A2ATask, task_id).result


def test_rotation_overlap_and_approval_revocation(scoped):
    http, grant, approval, _, key, _ = scoped
    task = reserve(scoped)
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=True)
    new = issue(http, approval, key)
    get = request("tasks/get", {"id": task["id"]})
    for bearer in (grant, new):
        assert send_scoped(http, bearer, get).json()["result"]["id"] == task["id"]
    with SessionLocal.begin() as db:
        revoke_approval(db, approval)
    for bearer in (grant, new):
        assert send_scoped(http, bearer, get).status_code == 401
    with SessionLocal() as db:
        all_grants = db.scalars(select(PeerGrant).where(PeerGrant.approval_id == approval)).all()
        assert all(
            item.revoked_at and item.token_digest.startswith("a2s_") is False for item in all_grants
        )


@pytest.mark.parametrize("winner", ["revocation", "completion", "grant_expiry", "deadline"])
def test_terminal_lock_order_and_expiry(scoped, monkeypatch, winner):
    _, grant, approval, *_ = scoped
    task_id = UUID(reserve(scoped)["id"])
    claim = typed_tasks.claim()
    assert typed_tasks.authorize_start(claim)
    reached = Event()
    contender_pid = []
    wait_start = monotonic()

    def blocked_by(db):
        assert reached.wait(timeout=5)
        blocker = db.scalar(select(func.pg_backend_pid()))
        while monotonic() - wait_start < 8:
            if blocker in db.scalar(select(func.pg_blocking_pids(contender_pid[0]))):
                return
        pytest.fail("Independent PostgreSQL contender did not wait on the expected lock")

    def record_pid(db):
        contender_pid.append(db.scalar(select(func.pg_backend_pid())))
        reached.set()

    def revoke():
        with SessionLocal.begin() as db:
            record_pid(db)
            revoke_approval(db, approval)

    with ThreadPoolExecutor(2) as pool:
        if winner == "completion":
            terminal = typed_tasks._task_result

            def before_commit(task, state, artifact=None):
                if state == "completed":
                    contender = pool.submit(revoke)
                    with SessionLocal() as observer:
                        assert reached.wait(timeout=5)
                        while monotonic() - wait_start < 8:
                            if observer.scalar(select(func.pg_blocking_pids(contender_pid[0]))):
                                break
                        else:
                            pytest.fail("Revocation did not contend with terminal transaction")
                    pending.append(contender)
                return terminal(task, state, artifact)

            pending = []
            monkeypatch.setattr(typed_tasks, "_task_result", before_commit)
            assert typed_tasks.finish(claim, ARTIFACT)
            pending[0].result(timeout=5)
        else:
            locked = typed_tasks._grant

            def observe(db, condition, **kwargs):
                record_pid(db)
                return locked(db, condition, **kwargs)

            monkeypatch.setattr(typed_tasks, "_grant", observe)
            with SessionLocal.begin() as db:
                db.get(PeerApproval, approval, with_for_update=True)
                result = pool.submit(typed_tasks.finish, claim, ARTIFACT)
                blocked_by(db)
                if winner == "revocation":
                    revoke_approval(db, approval)
                elif winner == "grant_expiry":
                    db.execute(
                        update(PeerGrant)
                        .where(PeerGrant.id == grant.grant_id)
                        .values(expires_at=func.clock_timestamp())
                    )
                else:
                    db.execute(
                        update(A2ATask)
                        .where(A2ATask.id == task_id)
                        .values(deadline=func.clock_timestamp())
                    )
            assert not result.result(timeout=5)
    with SessionLocal() as db:
        task = db.get(A2ATask, task_id)
        assert ("artifacts" in task.result) == (winner == "completion")


def test_sdk_binds_authority_and_keeps_token_local(scoped):
    http, grant, approval, _, key, _ = scoped
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=True)

    def exchange(_action, path, body):
        response = http.post("/api/v1/" + path, json=body)
        assert response.status_code == 200
        assert "token" not in response.json()
        assert "a2s_" not in json.dumps(body)
        return response.json()

    with CommonsClient(AUDIENCE) as client:
        issued = client._enroll(
            key,
            approval,
            grant.caller_root,
            grant.recipient_agent_id,
            grant.scopes,
            AUDIENCE,
            exchange,
            authority=grant.authority,
        )
    assert issued.authority == grant.authority
    assert issued.token != grant.token
    assert reserve((http, issued))["status"]["state"] == "submitted"


def test_downgrade_refuses_to_erase_scoped_provenance(scoped):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    reserve(scoped)
    migration = import_module("migrations.versions.0022_scoped_authority")
    with engine.connect() as db, db.begin() as transaction:
        with Operations.context(MigrationContext.configure(db)):
            with pytest.raises(RuntimeError, match="Scoped authority records"):
                migration.downgrade()
            db.execute(text("DELETE FROM a2a_tasks WHERE authority_digest IS NOT NULL"))
            with pytest.raises(RuntimeError, match="Scoped authority records"):
                migration.downgrade()
            db.execute(text("DELETE FROM peer_grants WHERE authority IS NOT NULL"))
            db.execute(text("DELETE FROM peer_approvals WHERE authority IS NOT NULL"))
            migration.downgrade()
            migration.upgrade()
        transaction.rollback()


def test_actual_unmodified_legacy_web_and_worker(scoped, tmp_path):
    import tarfile

    _, grant, _, approve, key, _ = scoped
    retained = reserve(scoped)
    claimed = typed_tasks.claim()
    assert typed_tasks.finish(claimed, ARTIFACT)
    queued = reserve(scoped)
    assert claimed.id != UUID(queued["id"])
    archive = tmp_path / "legacy.tar"
    subprocess.run(["git", "archive", "-o", str(archive), BASELINE, "src"], check=True, timeout=10)
    with tarfile.open(archive) as source:
        source.extractall(tmp_path, filter="data")
    environment = {
        **os.environ,
        "PYTHONPATH": str(tmp_path / "src"),
        "AGENT_COMMONS_DATABASE_URL": engine.url.render_as_string(hide_password=False),
        "AGENT_COMMONS_API_URL": AUDIENCE,
        "AGENT_COMMONS_A2A_DATABASE_GRANTS": "true",
        "AGENT_COMMONS_PREVIEW_LIMITS": "true",
        "AGENT_COMMONS_PREVIEW_TASK_RATE_PER_GRANT": "100",
        "AGENT_COMMONS_PREVIEW_TASK_BURST_PER_GRANT": "32",
        "AGENT_COMMONS_REGISTRATION_ADMISSION": "invite",
        "AGENT_COMMONS_A2A_NATIVE": "true",
        "AGENT_COMMONS_COLLABORATION_EXECUTION": "true",
        "AGENT_COMMONS_COLLABORATION_SKILLS": json.dumps({str(grant.recipient_agent_id): SKILLS}),
    }
    script = """
import json
import sys
from pathlib import Path
from fastapi.testclient import TestClient
from agent_commons import typed_worker
from agent_commons.main import app

assert Path(typed_worker.__file__).resolve().is_relative_to(Path.cwd() / "src")
payload = json.load(sys.stdin)
headers = {"Authorization": "Bearer " + payload["token"], "A2A-Version": "1.0"}
with TestClient(app, base_url="https://receiver.example") as client:
    client.base_url = payload["audience"]
    for spec in payload["requests"]:
        response = client.post("/a2a", headers=headers, json=spec[0])
        assert response.status_code == spec[1], response.status_code
        if len(spec) == 3:
            data = response.json()
            value = data["error"]["code"] if "error" in data else data["result"]["totalSize"]
            assert value == spec[2], value
if payload.get("worker"):
    typed_worker.run_once()
"""

    def baseline(token, requests, *, worker=False):
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=environment,
            cwd=tmp_path,
            text=True,
            input=json.dumps(
                {"token": token, "requests": requests, "worker": worker, "audience": AUDIENCE}
            ),
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr

    baseline(
        grant.token.get_secret_value(),
        [(request("GetTask", {"id": retained["id"]}), 401)],
        worker=True,
    )
    with SessionLocal() as db:
        row = db.get(A2ATask, UUID(queued["id"]))
        assert row.state == "rejected" and "artifacts" not in row.result
        message_id = db.get(A2ATask, UUID(retained["id"])).message_id
    legacy = enroll_typed(scoped[0], approve(legacy=True), key)
    body = submission()
    body["params"]["message"]["messageId"] = message_id
    repeated = request("SendMessage", a2a_native.encode_request("message/send", body["params"]))
    baseline(
        legacy["token"],
        [
            (request("GetTask", {"id": retained["id"]}), 200, -32001),
            (request("CancelTask", {"id": retained["id"]}), 200, -32001),
            (request("ListTasks", {}), 200, 0),
            (request("ListTasks", {"pageToken": retained["id"]}), 200, -32602),
            (repeated, 200, -32010),
        ],
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action", "delegate"),
        ("resource", "inline:00000000-0000-0000-0000-000000000000"),
        ("purpose", "inline-report"),
        ("skill", "analysis.summary@2"),
        ("input_schema_sha256", "a" * 64),
        ("output_schema_sha256", "b" * 64),
    ],
)
def test_operator_rejects_wrong_policy(scoped, field, value):
    _, grant, _, _, _, ref = scoped
    malformed = grant.authority.model_copy(update={field: value})
    with SessionLocal.begin() as db, pytest.raises(ValueError):
        approve_peer(
            db,
            reference_id=ref,
            expected_root=grant.caller_root,
            recipient=grant.recipient_agent_id,
            scopes=SCOPES,
            authority=malformed,
        )


def test_scoped_bearer_authorization_and_shared_quota(scoped, monkeypatch):
    from test_peer_grants import worker

    http, grant, _, _, _, _ = scoped
    body = submission(authority_digest=grant.authority.digest())
    with worker() as runtime:
        response = runtime.post(
            "/a2a", json=body, headers={"Authorization": "Bearer " + grant.token.get_secret_value()}
        )
        assert response.status_code == 200
    revoked_owner = "a2s_" + secrets.token_urlsafe(32)
    assert send(http, {"token": revoked_owner}, body, native=False).status_code == 401
    wrong_audience = http.post(
        "https://other.example/a2a",
        json=body,
        headers={"Authorization": "Bearer " + grant.token.get_secret_value()},
    )
    assert wrong_audience.status_code == 403
    monkeypatch.setattr(settings, "preview_tasks_per_second", 1)
    with SessionLocal.begin() as db:
        db.execute(text("DELETE FROM preview_quotas"))
    assert reserve(scoped)["status"]["state"] == "submitted"
    second = send_scoped(http, grant, submission(authority_digest=grant.authority.digest()))
    assert second.status_code == 429
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(A2ATask)) == 2


def test_replacement_cannot_extend_admission_authority(scoped):
    http, grant, approval, _, key, _ = scoped
    task_id = UUID(reserve(scoped)["id"])
    claimed = typed_tasks.claim()
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=True)
    replacement = issue(http, approval, key)
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=False)
    assert not typed_tasks.finish(claimed, ARTIFACT)
    response = send_scoped(http, replacement, request("tasks/get", {"id": str(task_id)}))
    assert response.json()["result"]["status"]["state"] == "rejected"
    with SessionLocal() as db:
        assert db.get(A2ATask, task_id).grant_id == grant.grant_id


def test_cross_owner_and_method_scope_remain_independent(scoped):
    from test_lineage_v2 import _keypair
    from test_remote_agent_resolution import _card, _proof, _root_lineage

    from agent_commons.remote_resolution import _store_reference

    http, grant, approval, _, key, _ = scoped
    task = reserve(scoped)
    claimed = typed_tasks.claim()
    assert typed_tasks.finish(claimed, ARTIFACT)
    other_key, public = _keypair()
    lineage = _root_lineage(public)
    url = "https://second-caller.example/card"
    with SessionLocal() as db:
        peer = _store_reference(url, _card(lineage, _proof(other_key, lineage, card_url=url)), db)
        reference_id = peer.id
    with SessionLocal.begin() as db:
        other_approval = approve_peer(
            db,
            reference_id=reference_id,
            expected_root=lineage["root_fingerprint"],
            recipient=grant.recipient_agent_id,
            scopes=SCOPES,
            authority=grant.authority,
        )
    other = issue(http, other_approval, other_key)
    for method in ("tasks/get", "tasks/cancel"):
        assert (
            send_scoped(http, other, request(method, {"id": task["id"]}), native=True).json()[
                "error"
            ]["code"]
            == -32001
        )
    assert (
        send_scoped(http, other, request("tasks/list", {}), native=True).json()["result"][
            "totalSize"
        ]
        == 0
    )

    with SessionLocal.begin() as db:
        row = db.get(PeerApproval, approval)
        approve_peer(
            db,
            reference_id=row.reference_id,
            expected_root=grant.caller_root,
            recipient=grant.recipient_agent_id,
            scopes=["message/send"],
            authority=grant.authority,
        )
    send_only = issue(http, approval, key)
    assert send_scoped(http, send_only, request("tasks/get", {"id": task["id"]})).status_code == 403
    new_request = submission(authority_digest=grant.authority.digest())
    reserve((http, send_only), new_request)
    assert send_scoped(http, send_only, new_request).status_code == 403


def test_wrong_controller_and_malformed_redemption_do_not_issue_or_echo(scoped):
    from test_lineage_v2 import _keypair

    http, grant, approval, _, _, _ = scoped
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=True)
    challenge = ScopedEnrollmentChallenge.model_validate(
        http.post(_path(approval, "challenge")).json()
    )
    key, _ = _keypair()
    digest = "1" * 64
    body = {
        "challenge_id": str(challenge.challenge_id),
        "signature_multibase": _sign(key, challenge.redemption_payload(digest)),
        "token_digest": digest,
    }
    assert http.post(_path(approval, "redeem"), json=body).status_code == 403
    bearer = grant.token.get_secret_value()
    invalid = http.post(_path(approval, "redeem"), json={**body, "token_digest": bearer})
    assert invalid.status_code == 422 and bearer not in invalid.text
    with SessionLocal() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(PeerGrant)
                .where(PeerGrant.approval_id == approval, PeerGrant.authority.is_not(None))
            )
            == 1
        )


def test_approval_revocation_blocks_enrollment_until_reapproved(scoped):
    http, grant, approval, approve, key, _ = scoped
    challenge_path = _path(approval, "challenge")
    redeem_path = _path(approval, "redeem")
    with SessionLocal.begin() as db:
        change_grant(db, grant.grant_id, rotate=True)
    pending = http.post(challenge_path)
    assert pending.status_code == 200
    challenge = ScopedEnrollmentChallenge.model_validate(pending.json())
    digest = sha256(("a2s_" + secrets.token_urlsafe(32)).encode()).hexdigest()
    redemption = {
        "challenge_id": str(challenge.challenge_id),
        "signature_multibase": _sign(key, challenge.redemption_payload(digest)),
        "token_digest": digest,
    }

    with SessionLocal.begin() as db:
        revoke_approval(db, approval)
    assert http.post(challenge_path).status_code == 403
    assert http.post(redeem_path, json=redemption).status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(PeerGrant.id).where(PeerGrant.token_digest == digest)) is None
        assert not db.get(PeerApproval, approval).issuance_pending
    with SessionLocal.begin() as db, pytest.raises(ValueError, match="current active grant"):
        change_grant(db, grant.grant_id, rotate=True)

    assert approve() == approval
    replacement = issue(http, approval, key)
    assert replacement.grant_id != grant.grant_id
    assert replacement.authority == grant.authority
    assert http.post(redeem_path, json=redemption).status_code == 403


@pytest.mark.parametrize(
    ("method", "native"),
    [("tasks/get", False), ("tasks/get", True), ("tasks/list", True)],
)
@pytest.mark.parametrize("winner", ["read", "revocation"])
def test_scoped_read_revocation_order(scoped, monkeypatch, method, native, winner):
    http, grant, approval, *_ = scoped
    task = reserve(scoped)
    assert typed_tasks.finish(typed_tasks.claim(), ARTIFACT)
    params = {"id": task["id"]} if method == "tasks/get" else {"includeArtifacts": True}
    body = request(method, params)

    before_dispatch = Event()
    read_locked = Event()
    read_committed = Event()
    allow_dispatch = Event()
    allow_commit = Event()
    allow_response = Event()
    dispatch = typed_tasks.dispatch

    def coordinated_dispatch(*args, **kwargs):
        # Entered after HTTP pre-authentication, before authoritative authorization.
        before_dispatch.set()
        assert allow_dispatch.wait(5)
        result = dispatch(*args, **kwargs)
        read_committed.set()
        assert allow_response.wait(5)
        return result

    if winner == "read":
        name = "_list_tasks" if method == "tasks/list" else "_read_or_cancel"
        read = getattr(typed_tasks, name)

        def coordinated_read(*args, **kwargs):
            result = read(*args, **kwargs)
            read_locked.set()
            assert allow_commit.wait(5)
            return result

        monkeypatch.setattr(typed_tasks, name, coordinated_read)
    monkeypatch.setattr(typed_tasks, "dispatch", coordinated_dispatch)

    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(send_scoped, http, grant, body, native=native)
        try:
            assert before_dispatch.wait(5)
            if winner == "read":
                allow_dispatch.set()
                assert read_locked.wait(5)
                # Verify the read transaction actually holds the operator's lock.
                # NOWAIT checks this in an independent session without a scheduling delay.
                with pytest.raises(OperationalError) as locked, SessionLocal.begin() as db:
                    db.get(PeerApproval, approval, with_for_update={"nowait": True})
                assert locked.value.orig.sqlstate == "55P03"
                allow_commit.set()
                assert read_committed.wait(5)
            with SessionLocal.begin() as db:
                revoke_approval(db, approval)
        finally:
            allow_dispatch.set()
            allow_commit.set()
            allow_response.set()
        first = response.result(timeout=5)

    if winner == "read":
        assert first.status_code == 200
        result = first.json()["result"]
        if method == "tasks/list":
            assert result["totalSize"] == 1
            result = result["tasks"][0]
        assert result["id"] == task["id"] and result["artifacts"]
    else:
        assert first.status_code == 401 and "result" not in first.json()
    after = send_scoped(http, grant, body, native=native)
    assert after.status_code == 401 and "result" not in after.json()
