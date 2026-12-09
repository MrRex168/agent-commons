from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from test_grant_status import status_peer as status_peer
from test_lineage_v2 import _keypair
from test_peer_grants import AUDIENCE
from test_peer_grants import enrollment as enrollment
from test_remote_agent_resolution import _card, _proof, _root_lineage

from agent_commons import cli, grant_status, outbound_https, protected_refresh
from agent_commons.client import CommonsClient, CommonsError, EndpointVerificationError
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.models import Agent
from agent_commons.outbound_a2a import BoundGrant, DestinationApproval
from agent_commons.peer_models import (
    ProtectedRefreshBinding,
    ProtectedRefreshCounter,
    ProtectedRefreshSlot,
)
from agent_commons.preview_limits import PreviewQuota, shard
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.remote_resolution import _store_reference

RECEIVER = "https://peer.example"
ENDPOINT = RECEIVER + "/a2a"
CARD = RECEIVER + "/api/v1/agents/nova/agent-card"


@pytest.fixture
def protected(status_peer, tmp_path, monkeypatch):
    _, peer = status_peer
    key, public = _keypair()
    peer.destination_key = key
    lineage = _root_lineage(public)
    proof = _proof(key, lineage, card_url=CARD, endpoint=ENDPOINT)
    card = _card(lineage, proof, endpoint=ENDPOINT)
    home_key = tmp_path / "home.key"
    home_key.write_bytes(peer.key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
    home_key.chmod(0o600)
    monkeypatch.setattr(settings, "experimental_refresh_key_file", str(home_key))
    monkeypatch.setattr(settings, "experimental_refresh_slots", 1)
    grant = uuid4()
    recipient = uuid4()
    with SessionLocal() as db:
        reference = _store_reference(CARD, card, db).id
    with SessionLocal.begin() as db:
        binding = protected_refresh.enroll(
            db,
            caller=UUID(peer.recipient.agent_id),
            reference=reference,
            grant=grant,
            handle=peer.handle,
            recipient=recipient,
            audience=RECEIVER,
        )
        db.add(ProtectedRefreshSlot(id=0))
    app = FastAPI()
    app.include_router(protected_refresh.router)
    with TestClient(app, base_url=AUDIENCE) as http:
        yield http, peer, card, binding, grant, recipient, reference, public


def test_home_checks_live_status_then_fresh_card(protected, monkeypatch):
    http, peer, card, binding, grant, recipient, reference, _ = protected
    events = []

    def request(url, **kwargs):
        events.append(url)
        assert "bearer" not in kwargs
        with SessionLocal() as db:
            assert db.get(ProtectedRefreshSlot, 0).owner is not None
        if url.endswith(grant_status.PATH):
            assert f"Grant-Status-Grant: {grant}" in kwargs["status_headers"]
            assert f"Grant-Status-Recipient: {recipient}" in kwargs["status_headers"]
            return b""
        assert kwargs.get("status_headers") is None
        return card.model_dump_json().encode()

    monkeypatch.setattr(outbound_https, "request", request)
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    response = http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth)
    assert response.status_code == 200
    assert UUID(response.json()["id"]) == reference
    assert response.json()["caller_root"] == peer.recipient.root
    assert events == [RECEIVER + grant_status.PATH, CARD]
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshSlot, 0).owner is None
        assert db.get(PreviewQuota, "resolution") is None


def test_invalid_owner_and_grant_never_trigger_egress(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected
    monkeypatch.setattr(
        outbound_https, "request", lambda *a, **kw: pytest.fail("unexpected egress")
    )
    path = f"/api/v1/peers/protected-refresh/{binding}/"
    assert http.post(path + str(grant)).status_code == 401
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    assert http.post(path + str(uuid4()), headers=auth).status_code == 403
    with SessionLocal() as db:
        assert db.scalars(select(PreviewQuota)).all() == []


def test_status_denial_and_abandoned_leases(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    path = f"/api/v1/peers/protected-refresh/{binding}/{grant}"

    def denied(url, **kwargs):
        assert url == RECEIVER + grant_status.PATH
        raise outbound_https.UnexpectedStatus(403)

    monkeypatch.setattr(outbound_https, "request", denied)
    with SessionLocal.begin() as db:
        slot = db.get(ProtectedRefreshSlot, 0)
        slot.owner = uuid4()
        slot.expires_at = datetime.now(UTC) + timedelta(seconds=20)
    assert http.post(path, headers=auth).status_code == 429
    with SessionLocal.begin() as db:
        slot = db.get(ProtectedRefreshSlot, 0)
        slot.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert http.post(path, headers=auth).status_code == 403
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshSlot, 0).owner is None


def test_sdk_protected_failure_does_not_fallback(protected):
    _, peer, _, binding, grant_id, recipient, reference, controller = protected
    auth_paths = []
    api_key = peer.recipient.api_key
    task_bearer = "a2a_" + "A" * 43
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    grant = BoundGrant(
        destination=DestinationApproval(
            reference_id=reference,
            peer_root=peer.recipient.root,
            controller=controller,
            recipient_agent_id=recipient,
            endpoint=ENDPOINT,
        ),
        home_origin=AUDIENCE,
        protected_refresh_id=binding,
        expires_at=deadline,
        identity_sequence=0,
        location_sequence=1,
        grant={
            "grant_id": grant_id,
            "audience": RECEIVER,
            "caller_root": peer.recipient.root,
            "recipient_agent_id": recipient,
            "scopes": ["message/send", "tasks/get"],
            "expires_at": deadline,
            "token": task_bearer,
        },
    )

    def send(request):
        auth_paths.append(request.url.path)
        assert request.headers["authorization"] == f"Bearer {api_key}"
        assert task_bearer.encode() not in request.content
        return httpx.Response(429)

    with CommonsClient(AUDIENCE, api_key=api_key, transport=httpx.MockTransport(send)) as sdk:
        with pytest.raises(EndpointVerificationError) as error:
            sdk.send_task(grant, "hello", message_id="must-stop")
    assert error.value.status == 429
    assert auth_paths == [f"/api/v1/peers/protected-refresh/{binding}/{grant_id}"]


def test_simultaneous_worker_cannot_exceed_shared_slots(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    path = f"/api/v1/peers/protected-refresh/{binding}/{grant}"
    entered, finish = Event(), Event()

    def status(url, **kwargs):
        assert url == RECEIVER + grant_status.PATH
        entered.set()
        assert finish.wait(5)
        raise outbound_https.TransferError("Test cancellation during egress")

    monkeypatch.setattr(outbound_https, "request", status)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(http.post, path, headers=auth)
        try:
            assert entered.wait(5)
            assert http.post(path, headers=auth).status_code == 429
        finally:
            finish.set()
        assert pending.result(timeout=5).status_code == 503
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshSlot, 0).owner is None


def _clone_binding(db, base_id, new_id, *, caller=None, audience=None):
    base = db.get(ProtectedRefreshBinding, base_id)
    clone = ProtectedRefreshBinding(
        id=new_id,
        caller_id=caller or base.caller_id,
        reference_id=base.reference_id,
        grant_id=uuid4(),
        handle=uuid4(),
        recipient=base.recipient,
        caller_root=base.caller_root,
        caller_location_digest=base.caller_location_digest,
        home=base.home,
        audience=audience or base.audience,
        location_digest=base.location_digest,
    )
    db.add(clone)
    return clone


def _reserve_binding(binding):
    with SessionLocal.begin() as db:
        record = db.get(ProtectedRefreshBinding, binding)
        protected_refresh._reserve(db, record, uuid4())


def test_former_binding_shard_collision_has_independent_windows(protected):
    _, _, _, binding, *_ = protected
    colliding = next(
        identifier
        for value in range(10_000)
        if (identifier := UUID(int=value)) != binding
        and shard(str(identifier)) == shard(str(binding))
    )
    limit = settings.experimental_refresh_caller_per_minute
    with SessionLocal.begin() as db:
        _clone_binding(db, binding, colliding)
        old = db.scalar(select(func.clock_timestamp())) - timedelta(seconds=10)
        db.add(ProtectedRefreshCounter(binding_id=binding, timestamps=[old] * limit))

    with pytest.raises(HTTPException) as denied:
        _reserve_binding(binding)
    assert denied.value.status_code == 429

    _reserve_binding(colliding)
    with SessionLocal() as db:
        assert len(db.get(ProtectedRefreshCounter, binding).timestamps) == limit
        assert len(db.get(ProtectedRefreshCounter, colliding).timestamps) == 1


@pytest.mark.parametrize("seconds", [1, 60])
def test_full_exact_window_rejects_before_egress_then_ages_out(protected, monkeypatch, seconds):
    http, peer, _, binding, grant, *_ = protected
    limit = (
        settings.experimental_refresh_caller_per_second
        if seconds == 1
        else settings.experimental_refresh_caller_per_minute
    )
    monkeypatch.setattr(
        outbound_https, "request", lambda *a, **kw: pytest.fail("unexpected egress")
    )
    with SessionLocal.begin() as db:
        now = db.scalar(select(func.clock_timestamp()))
        stamp = now + timedelta(seconds=2) if seconds == 1 else now - timedelta(seconds=10)
        db.add(ProtectedRefreshCounter(binding_id=binding, timestamps=[stamp] * limit))
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    response = http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth)
    assert response.status_code == 429
    with SessionLocal.begin() as db:
        assert db.scalars(select(PreviewQuota)).all() == []
        counter = db.get(ProtectedRefreshCounter, binding)
        assert len(counter.timestamps) == limit
        counter.timestamps = [now - timedelta(seconds=61)] * limit
    _reserve_binding(binding)
    with SessionLocal() as db:
        assert len(db.get(ProtectedRefreshCounter, binding).timestamps) == 1


@pytest.mark.parametrize("dimension", ["caller", "origin", "home"])
def test_later_shared_quota_rejection_rolls_back_exact_admission(protected, monkeypatch, dimension):
    _, _, _, binding, *_ = protected
    other = uuid4()
    with SessionLocal.begin() as db:
        caller = None
        if dimension != "caller":
            primary = db.get(ProtectedRefreshBinding, binding)
            caller = next(
                value
                for i in range(1, 10_000)
                if shard(str(value := UUID(int=i))) != shard(str(primary.caller_id))
            )
            db.add(Agent(id=caller, name="other-protected-caller", api_key_hash="a" * 64))
        origin = None
        if dimension == "home":
            origin = next(
                value
                for i in range(1, 1_000)
                if shard(value := f"https://host{i}.example") != shard(RECEIVER)
            )
        _clone_binding(db, binding, other, caller=caller, audience=origin)
    limit_name = "caller" if dimension == "caller" else "home"
    monkeypatch.setattr(settings, f"experimental_refresh_{limit_name}_per_minute", 1)

    _reserve_binding(binding)
    with SessionLocal.begin() as db:
        slot = db.get(ProtectedRefreshSlot, 0)
        slot.owner, slot.expires_at = None, None
    with pytest.raises(HTTPException) as denied:
        _reserve_binding(other)
    assert denied.value.status_code == 429
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshCounter, other) is None
        assert db.get(ProtectedRefreshSlot, 0).owner is None


@pytest.mark.parametrize("existing", [False, True])
def test_workers_share_one_exact_admission_at_boundary(protected, monkeypatch, existing):
    _, _, _, binding, *_ = protected
    monkeypatch.setattr(settings, "experimental_refresh_caller_per_minute", 2 if existing else 1)
    if existing:
        with SessionLocal.begin() as db:
            old = db.scalar(select(func.clock_timestamp())) - timedelta(seconds=10)
            db.add(ProtectedRefreshCounter(binding_id=binding, timestamps=[old]))
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        try:
            _reserve_binding(binding)
        except HTTPException as exc:
            return exc.status_code
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(attempt) for _ in range(2)]
        assert sorted(job.result(timeout=5) for job in jobs) == [200, 429]
    with SessionLocal() as db:
        assert len(db.get(ProtectedRefreshCounter, binding).timestamps) == (2 if existing else 1)


def test_warm_shared_buckets_serialize_across_bindings(protected, monkeypatch):
    _, _, _, binding, *_ = protected
    other = uuid4()
    monkeypatch.setattr(settings, "experimental_refresh_slots", 4)
    with SessionLocal.begin() as db:
        _clone_binding(db, binding, other)
        db.add_all(ProtectedRefreshSlot(id=index) for index in range(1, 4))

    _reserve_binding(binding)
    _reserve_binding(other)
    monkeypatch.setattr(settings, "experimental_refresh_home_per_minute", 3)
    barrier = Barrier(2)

    def attempt(identifier):
        barrier.wait(timeout=5)
        try:
            _reserve_binding(identifier)
        except HTTPException as exc:
            return exc.status_code
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, (binding, other))) == [200, 429]

    with SessionLocal() as db:
        assert len(db.get(PreviewQuota, "protected:home:minute").timestamps) == 3
        assert sorted(
            len(db.get(ProtectedRefreshCounter, item).timestamps) for item in (binding, other)
        ) == [1, 2]


def test_warm_shared_lock_timeout_denies_egress_and_rolls_back(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected
    _reserve_binding(binding)
    with SessionLocal.begin() as db:
        slot = db.get(ProtectedRefreshSlot, 0)
        slot.owner, slot.expires_at = None, None

    monkeypatch.setattr(
        outbound_https, "request", lambda *a, **kw: pytest.fail("unexpected egress")
    )
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    with SessionLocal.begin() as blocking:
        blocking.get(PreviewQuota, "protected:home:minute", with_for_update=True)
        response = http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth)
        assert response.status_code == 503

    with SessionLocal() as db:
        assert len(db.get(ProtectedRefreshCounter, binding).timestamps) == 1
        assert len(db.get(PreviewQuota, "protected:home:minute").timestamps) == 1
        assert db.get(ProtectedRefreshSlot, 0).owner is None


def test_unbind_cascades_exact_counter_and_denies_egress(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected
    _reserve_binding(binding)
    args = cli._parser().parse_args(["peer-unbind-refresh", "--binding", str(binding)])
    cli.run(args)
    monkeypatch.setattr(
        outbound_https, "request", lambda *a, **kw: pytest.fail("unexpected egress")
    )
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    assert (
        http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth).status_code
        == 403
    )
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshBinding, binding) is None
        assert db.get(ProtectedRefreshCounter, binding) is None


def test_database_failure_rolls_back_exact_counter_before_egress(protected, monkeypatch):
    http, peer, _, binding, grant, *_ = protected

    def unavailable(db, *args):
        assert db.get(ProtectedRefreshCounter, binding) is not None
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(protected_refresh, "consume_refresh_shared", unavailable)
    monkeypatch.setattr(
        outbound_https, "request", lambda *a, **kw: pytest.fail("unexpected egress")
    )
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    assert (
        http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth).status_code
        == 503
    )
    with SessionLocal() as db:
        assert db.get(ProtectedRefreshCounter, binding) is None
        assert db.get(ProtectedRefreshSlot, 0).owner is None


@pytest.mark.parametrize("status", [403, 429, 503])
def test_status_denial_preserves_code_without_card_fetch(protected, monkeypatch, status):
    http, peer, _, binding, grant, *_ = protected

    def deny(url, **kwargs):
        assert url == RECEIVER + grant_status.PATH
        raise outbound_https.UnexpectedStatus(status)

    monkeypatch.setattr(outbound_https, "request", deny)
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    response = http.post(f"/api/v1/peers/protected-refresh/{binding}/{grant}", headers=auth)
    assert response.status_code == status
    if status == 429:
        assert response.headers["Retry-After"] == "1"


def test_new_signed_location_fences_the_counted_binding(protected, monkeypatch):
    http, peer, _, binding, grant, _, reference, public = protected
    lineage = _root_lineage(public)
    signed = _proof(peer.destination_key, lineage, card_url=CARD, endpoint=ENDPOINT, counter=2)
    newer = _card(lineage, signed, endpoint=ENDPOINT)
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return b"" if url.endswith(grant_status.PATH) else newer.model_dump_json().encode()

    monkeypatch.setattr(outbound_https, "request", fetch)
    auth = {"Authorization": f"Bearer {peer.recipient.api_key}"}
    path = f"/api/v1/peers/protected-refresh/{binding}/{grant}"
    assert http.post(path, headers=auth).status_code == 403
    assert http.post(path, headers=auth).status_code == 403
    assert calls == [RECEIVER + grant_status.PATH, CARD]
    with SessionLocal() as db:
        assert db.get(RemoteAgentReference, reference).location_sequence == 2
        assert len(db.get(ProtectedRefreshCounter, binding).timestamps) == 1
        assert db.get(ProtectedRefreshSlot, 0).owner is None


@pytest.mark.parametrize("case", ["current", "older_home", "wrong_root", "denied", "limited"])
def test_typed_protected_root_check_precedes_native_bearer(protected, monkeypatch, case):
    _, peer, card, binding, grant_id, recipient, reference, controller = protected
    root = peer.recipient.root
    destination_root = card.capabilities.extensions[0].params["rootFingerprint"]
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    grant = BoundGrant(
        destination=DestinationApproval(
            reference_id=reference,
            peer_root=destination_root,
            controller=controller,
            recipient_agent_id=recipient,
            endpoint=ENDPOINT,
            native_card_url=RECEIVER + "/api/v1/agents/nova/agent-card/v1",
        ),
        home_origin=AUDIENCE,
        protected_refresh_id=binding,
        expires_at=deadline,
        identity_sequence=0,
        location_sequence=1,
        grant={
            "grant_id": grant_id,
            "audience": RECEIVER,
            "caller_root": root,
            "recipient_agent_id": recipient,
            "scopes": ["message/send", "tasks/get", "a2a/1.0"],
            "expires_at": deadline,
            "token": "a2c_" + "Z" * 43,
            "version": 2,
            "skills": ["analysis.summary@1"],
        },
    )
    calls = []
    refresh = {
        "identity_verified": True,
        "lineage_verified": True,
        "endpoint_authorization_status": "authorized",
        "id": str(reference),
        "root_fingerprint": destination_root,
        "current_controller_public_key": controller,
        "a2a_url": ENDPOINT,
        "preferred_transport": "JSONRPC",
        "card_url": CARD,
        "identity_sequence": 0,
        "card_snapshot": card.model_dump(mode="json"),
        "caller_root": root,
    }
    if case == "older_home":
        del refresh["caller_root"]
    if case == "wrong_root":
        refresh["caller_root"] = destination_root

    def transport(request):
        assert request.headers["authorization"] == "Bearer " + peer.recipient.api_key
        assert grant.grant.token.get_secret_value().encode() not in request.content
        if request.url.path.endswith("/me/identity"):
            calls.append("identity")
            return httpx.Response(200, json={"fingerprint": root})
        assert request.url.path.endswith(f"/protected-refresh/{binding}/{grant_id}")
        calls.append("refresh")
        if case in ("denied", "limited"):
            return httpx.Response(403 if case == "denied" else 429)
        return httpx.Response(200, json=refresh)

    def native_verify(self, approved, authorization, *, end):
        calls.append("native_card")
        return authorization

    def outbound(action, url, payload, *, bearer, **kwargs):
        assert url == ENDPOINT and bearer == grant.grant.token.get_secret_value()
        calls.append("rpc")
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {}}

    monkeypatch.setattr(CommonsClient, "_verify_native_destination", native_verify)
    monkeypatch.setattr("agent_commons.client._outbound_json", outbound)
    with CommonsClient(
        AUDIENCE, api_key=peer.recipient.api_key, transport=httpx.MockTransport(transport)
    ) as sdk:
        if case in ("current", "older_home"):
            sdk._typed_rpc(grant, "tasks/get", {"id": str(uuid4())})
            expected = ["identity"] if case == "older_home" else []
            assert calls == ["refresh", *expected, "native_card", "rpc"]
        else:
            with pytest.raises(CommonsError) as denied:
                sdk._typed_rpc(grant, "tasks/get", {"id": str(uuid4())})
            if case == "wrong_root":
                assert denied.value.reason == "scope_denied"
            if case == "limited":
                assert denied.value.status == 429
                assert denied.value.reason == "rate_limited"
            if case == "denied":
                assert denied.value.status == 403
            assert calls == ["refresh"]
