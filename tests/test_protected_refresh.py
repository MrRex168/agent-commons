from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_grant_status import status_peer as status_peer
from test_lineage_v2 import _keypair
from test_peer_grants import AUDIENCE
from test_peer_grants import enrollment as enrollment
from test_remote_agent_resolution import _card, _proof, _root_lineage

from agent_commons import grant_status, outbound_https, protected_refresh
from agent_commons.client import CommonsClient, EndpointVerificationError
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.outbound_a2a import BoundGrant, DestinationApproval
from agent_commons.peer_models import ProtectedRefreshSlot
from agent_commons.preview_limits import PreviewQuota
from agent_commons.remote_resolution import _store_reference

RECEIVER = "https://peer.example"
ENDPOINT = RECEIVER + "/a2a"
CARD = RECEIVER + "/api/v1/agents/nova/agent-card"


@pytest.fixture
def protected(status_peer, tmp_path, monkeypatch):
    _, peer = status_peer
    key, public = _keypair()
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
