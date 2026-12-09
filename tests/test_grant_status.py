from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from test_lineage_v2 import _keypair, _recover, _set_policy, _signature
from test_peer_grants import AUDIENCE, SCOPES, TASK, challenge, redeem
from test_peer_grants import enrollment as enrollment

from agent_commons import a2a_tasks, grant_status, peer_enrollment
from agent_commons.api_v1 import router as api_router
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.peer_enrollment import approve_peer, revoke_approval
from agent_commons.peer_models import GrantStatusCredential, PeerGrant
from agent_commons.preview_limits import PreviewQuota, shard
from agent_commons.remote_models import RemoteAgentReference
from scripts import agent_internet_live as demo

HOME = "https://directory.example"
# The operator fixture uses its own public key, independent of either controller.


def _status_app():
    app = FastAPI()
    for router in (api_router, a2a_tasks.router, peer_enrollment.router, grant_status.router):
        app.include_router(router)
    return app


@pytest.fixture
def status_peer(enrollment, monkeypatch):
    _, _, caller_key, caller_root, _, reference_id = enrollment
    monkeypatch.setattr(settings, "experimental_grant_status", True)
    with TestClient(_status_app(), base_url=AUDIENCE) as http:
        node = SimpleNamespace(url=AUDIENCE)
        recipient = demo.register(http, node, "nova")
        demo.publish(http, node, recipient, 1)
        with SessionLocal.begin() as db:
            approval = approve_peer(
                db,
                reference_id=reference_id,
                expected_root=caller_root,
                recipient=UUID(recipient.agent_id),
                scopes=SCOPES,
            )
        grant = redeem(http, approval, caller_key, challenge(http, approval)).json()
        home_key, home_public = _keypair()
        with SessionLocal.begin() as db:
            handle = grant_status.issue_status_credential(
                db, UUID(grant["grant_id"]), HOME, home_public
            )
        yield (
            http,
            SimpleNamespace(
                approval=approval,
                grant=grant,
                handle=handle,
                key=home_key,
                public_key=home_public,
                recipient=recipient,
                node=node,
                reference=reference_id,
            ),
        )


def headers(
    peer,
    *,
    handle=None,
    home=HOME,
    audience=AUDIENCE,
    key=None,
    stamp=None,
    association=None,
):
    stamp = int(datetime.now(UTC).timestamp()) if stamp is None else stamp
    nonce = uuid4()
    handle = handle or peer.handle
    signature = _signature(
        key or peer.key,
        grant_status.signing_payload(handle, home, audience, stamp, nonce, association),
    )
    result = {
        "Authorization": f"GrantStatus {handle}",
        "Grant-Status-Time": str(stamp),
        "Grant-Status-Nonce": str(nonce),
        "Grant-Status-Proof": signature,
    }

    if association is not None:
        result.update(
            {
                "Grant-Status-Grant": str(association.grant_id),
                "Grant-Status-Recipient": str(association.recipient),
                "Grant-Status-Caller": association.caller_root,
                "Grant-Status-Location": association.location_digest,
                "Grant-Status-Caller-Location": association.caller_location_digest,
            }
        )
    return result


def test_status_is_empty_and_cannot_authorize_tasks(status_peer):
    http, peer = status_peer
    request = headers(peer)
    response = http.post(grant_status.PATH, headers=request)
    assert (response.status_code, response.content, response.headers["cache-control"]) == (
        204,
        b"",
        "no-store",
    )
    assert http.post(grant_status.PATH, headers=request).status_code == 403
    assert http.post("/a2a", headers=request, json=TASK).status_code == 401
    assert (
        http.post(
            grant_status.PATH, headers={"Authorization": f"Bearer {peer.grant['token']}"}
        ).status_code
        == 403
    )
    with SessionLocal() as db:
        assert db.get(PreviewQuota, "tasks") is None
        assert db.get(PeerGrant, UUID(peer.grant["grant_id"])).rate_next_at is None


@pytest.mark.parametrize("change", ["home", "audience", "key", "handle", "stale"])
def test_status_rejects_substitution(status_peer, change):
    http, peer = status_peer
    options = {
        "home": {"home": "https://other.example"},
        "audience": {"audience": "https://other.example"},
        "key": {"key": _keypair()[0]},
        "handle": {"handle": uuid4()},
        "stale": {"stamp": int(datetime.now(UTC).timestamp()) - 30},
    }
    response = http.post(grant_status.PATH, headers=headers(peer, **options[change]))
    assert response.status_code == 403
    assert response.json() == {"detail": "Grant status unavailable"}


@pytest.mark.parametrize(
    "change",
    [
        "revoked",
        "expired",
        "caller rotation",
        "caller move",
        "recipient move",
        "recipient rotation",
        "recipient recovery",
    ],
)
def test_status_rechecks_live_state(status_peer, change):
    http, peer = status_peer
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 204
    with SessionLocal.begin() as db:
        if change == "revoked":
            revoke_approval(db, peer.approval)
        elif change == "expired":
            db.get(PeerGrant, UUID(peer.grant["grant_id"])).expires_at = datetime.now(
                UTC
            ) - timedelta(seconds=1)
        elif change == "caller rotation":
            db.get(RemoteAgentReference, peer.reference).identity_sequence += 1
        elif change == "caller move":
            db.get(RemoteAgentReference, peer.reference).location_digest = "a" * 64
    if change == "recipient move":
        demo.publish(http, peer.node, peer.recipient, 2)
    if change in ("recipient rotation", "recipient recovery"):
        auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
        new_key, new_public = _keypair()
        if change == "recipient recovery":
            recovery, recovery_public = _keypair()
            _set_policy(http, auth, peer.recipient.key, recovery, recovery_public)
            _recover(http, auth, recovery, new_key, new_public)
        else:
            base = "/api/v1/agents/me/identity/rotation"
            issued = http.post(
                base + "/challenge", headers=auth, json={"new_public_key_multibase": new_public}
            )
            assert issued.status_code == 200
            payload = issued.json()
            completed = http.post(
                base + "/complete",
                headers=auth,
                json={
                    "challenge_id": payload["challenge_id"],
                    "previous_signature_multibase": _signature(
                        peer.recipient.key, payload["payload"]
                    ),
                    "new_signature_multibase": _signature(new_key, payload["payload"]),
                },
            )
            assert completed.status_code == 200
        peer.recipient.key = new_key
        demo.publish(http, peer.node, peer.recipient, 2)
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 403


def test_status_reissue_replaces_handle(status_peer):
    http, peer = status_peer
    with SessionLocal.begin() as db:
        new = grant_status.issue_status_credential(
            db, UUID(peer.grant["grant_id"]), HOME, peer.public_key
        )
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 403
    assert http.post(grant_status.PATH, headers=headers(peer, handle=new)).status_code == 204
    with SessionLocal() as db:
        assert db.scalars(select(GrantStatusCredential.id)).all() == [new]


def test_concurrent_replay_rejected_across_app_workers(status_peer):
    _, peer = status_peer
    request = headers(peer)

    def send():
        with TestClient(_status_app(), base_url=AUDIENCE) as client:
            return client.post(grant_status.PATH, headers=request).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: send(), range(2))) == [204, 403]


def test_quota_and_storage_error_fail_closed(status_peer, monkeypatch):
    http, peer = status_peer
    with SessionLocal.begin() as db:
        bucket = f"grant-status-grant:{shard(peer.grant['grant_id'])}"
        db.add(
            PreviewQuota(bucket=bucket, timestamps=[datetime.now(UTC) + timedelta(minutes=1)] * 4)
        )
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 429

    def unavailable(*args, **kwargs):
        raise OperationalError(None, None, RuntimeError("database down"))

    monkeypatch.setattr(grant_status, "consume", unavailable)
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 503


@pytest.mark.parametrize("collides", [False, True])
def test_distinct_grants_can_contend_in_status_shard(
    status_peer, enrollment, monkeypatch, collides
):
    http, peer = status_peer
    _, _, caller_key, caller_root, _, reference_id = enrollment
    first = UUID(peer.grant["grant_id"])
    second = next(
        candidate
        for number in range(4096)
        if (candidate := UUID(int=number + 1)) != first
        and (shard(str(candidate)) == shard(str(first))) == collides
    )
    recipient = demo.register(http, peer.node, "other-nova")
    demo.publish(http, peer.node, recipient, 1)
    with SessionLocal.begin() as db:
        approval = approve_peer(
            db,
            reference_id=reference_id,
            expected_root=caller_root,
            recipient=UUID(recipient.agent_id),
            scopes=SCOPES,
        )

    pending = challenge(http, approval)
    with monkeypatch.context() as patch:
        patch.setattr(peer_enrollment, "uuid4", lambda: second)
        issued = redeem(http, approval, caller_key, pending)
    assert issued.json()["grant_id"] == str(second)

    with SessionLocal.begin() as db:
        second_handle = grant_status.issue_status_credential(db, second, HOME, peer.public_key)
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 204
    with SessionLocal.begin() as db:
        now = db.scalar(select(func.clock_timestamp()))
        first_bucket = db.get(PreviewQuota, f"grant-status-grant:{shard(str(first))}")
        # Model a full window from the first grant with deterministic margin.
        # The second grant has not made a request and shared ingress is below its limit.
        first_bucket.timestamps = [now + timedelta(seconds=10)] * 4

    result = http.post(grant_status.PATH, headers=headers(peer, handle=second_handle))
    assert result.status_code == (429 if collides else 204)
    with SessionLocal.begin() as db:
        now = db.scalar(select(func.clock_timestamp()))
        first_bucket = db.get(PreviewQuota, f"grant-status-grant:{shard(str(first))}")
        first_bucket.timestamps = [now - timedelta(seconds=2)] * 4
    assert (
        http.post(grant_status.PATH, headers=headers(peer, handle=second_handle)).status_code == 204
    )


def test_committed_revoke_after_positive_status_denies_dispatch(status_peer):
    http, peer = status_peer
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 204
    with SessionLocal.begin() as db:
        revoke_approval(db, peer.approval)
    task_headers = {"Authorization": f"Bearer {peer.grant['token']}"}
    assert http.post("/a2a", headers=task_headers, json=TASK).status_code == 401


def test_disabled_status_does_not_consume_quota(status_peer, monkeypatch):
    http, peer = status_peer
    monkeypatch.setattr(settings, "experimental_grant_status", False)
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 404
    with SessionLocal() as db:
        assert db.get(PreviewQuota, "grant-status-ingress") is None


def test_observed_location_change_cannot_reactivate_via_older_card(status_peer):
    http, peer = status_peer
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    profile = http.get("/api/v1/agents/me/profile", headers=auth).json()
    demo.publish(http, peer.node, peer.recipient, 2)
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 403
    restored = http.put(
        "/api/v1/agents/me/profile", headers=auth, json={"metadata": profile["metadata"]}
    )
    assert restored.status_code == 200
    assert http.post(grant_status.PATH, headers=headers(peer)).status_code == 403
    with pytest.raises(HTTPException), SessionLocal.begin() as db:
        grant_status.issue_status_credential(
            db, UUID(peer.grant["grant_id"]), HOME, peer.public_key
        )


@pytest.mark.parametrize("wrong", ["grant_id", "recipient", "caller_root", "location_digest", None])
def test_status_requires_exact_v2_association(status_peer, wrong):
    http, peer = status_peer
    with SessionLocal() as db:
        stored = db.get(GrantStatusCredential, peer.handle)
        location, caller_location = stored.recipient_location, stored.caller_location
    expected = grant_status.GrantAssociation(
        grant_id=UUID(peer.grant["grant_id"]),
        recipient=UUID(peer.recipient.agent_id),
        caller_root=peer.grant["caller_root"],
        location_digest=location,
        caller_location_digest=caller_location,
    )
    if wrong:
        value = "sha256:" + "0" * 64 if wrong == "caller_root" else uuid4()
        if wrong == "location_digest":
            value = "0" * 64
        expected = expected.model_copy(update={wrong: value})
    result = http.post(grant_status.PATH, headers=headers(peer, association=expected))
    assert result.status_code == (403 if wrong else 204)


def test_invalidation_rollback_and_concurrent_retry(status_peer):
    http, peer = status_peer
    demo.publish(http, peer.node, peer.recipient, 2)
    grant = UUID(peer.grant["grant_id"])
    with SessionLocal() as db:
        assert not grant_status._status(
            db, peer.handle, grant, int(datetime.now(UTC).timestamp()), uuid4()
        )
        assert db.get(GrantStatusCredential, peer.handle).invalidated
        db.rollback()
    with SessionLocal() as db:
        assert not db.get(GrantStatusCredential, peer.handle).invalidated

    def send(_):
        with TestClient(_status_app(), base_url=AUDIENCE) as worker:
            return worker.post(grant_status.PATH, headers=headers(peer)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(send, range(2))) == [403, 403]
    with SessionLocal() as db:
        assert db.get(GrantStatusCredential, peer.handle).invalidated
