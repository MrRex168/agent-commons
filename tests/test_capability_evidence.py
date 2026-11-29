from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
import test_onboarding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select
from test_lineage_v2 import _keypair, _recover, _set_policy
from test_onboarding import ATLAS_CARD, invite, transport_for
from test_peer_grants import worker
from test_remote_agent_resolution import _root_lineage

from agent_commons import remote_resolution
from agent_commons.a2a import A2AAgentCard
from agent_commons.capability_evidence import (
    EXTENSION_URI,
    CapabilityDeclaration,
    CapabilityEvidence,
    CapabilityIssuer,
    SignedCapability,
    schema_digests,
    verify_capability,
)
from agent_commons.client import (
    CommonsClient,
    CommonsError,
    OutboundResponseError,
    _sign,
    public_multikey,
)
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.endpoint_authorization import (
    SOVEREIGN_ENDPOINT_EXTENSION_URI,
    EndpointAuthorization,
)
from agent_commons.lineage import PortableIdentityLineage
from agent_commons.models import Agent

server = test_onboarding.server
SKILL = "analysis.summary@1"
NOW = datetime.fromtimestamp(1_700_000_000, UTC)


def by_uri(card, uri=EXTENSION_URI):
    return [
        extension["params"]
        for extension in card["capabilities"]["extensions"]
        if extension["uri"] == uri
    ]


def vector():
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    controller = public_multikey(key)
    lineage = PortableIdentityLineage.model_validate(_root_lineage(controller))
    root = lineage.root_fingerprint
    location = EndpointAuthorization(
        version=1,
        root_fingerprint=root,
        controller_public_key_multibase=controller,
        identity_sequence=0,
        location_sequence=1,
        card_url=ATLAS_CARD,
        a2a_url="https://atlas.example/a2a",
        transport="JSONRPC",
        issued_at=int(NOW.timestamp()),
        expires_at=int(NOW.timestamp()) + 3600,
    )
    input_digest, output_digest = schema_digests(SKILL)
    claim = CapabilityDeclaration(
        version=1,
        subject_root=root,
        issuer=CapabilityIssuer(
            kind="self",
            root=root,
            key_purpose="sovereign-controller",
            public_key_multibase=controller,
            identity_sequence=0,
        ),
        skill=SKILL,
        input_schema_sha256=input_digest,
        output_schema_sha256=output_digest,
        scope="advertise",
        location_sha256=location.digest(),
        issued_at=location.issued_at,
        expires_at=location.expires_at,
    )
    return key, lineage, location, claim


def sign(key, claim):
    return SignedCapability(
        declaration=claim, signature_multibase=_sign(key, claim.signing_payload())
    )


def test_deterministic_vector():
    key, lineage, location, claim = vector()
    signed = sign(key, claim)
    expected = (
        "z4ZobSo6S7CZGWmap31mfSwMskY2aYRg1XzJhZQodHfxxP6Zu434UHTaQGv4AoXZKFyhDQ7HxLt7BvGCqBmtZiLJu"
    )
    assert signed.signature_multibase == expected
    result = verify_capability(signed, lineage, location, now=NOW)
    assert result.status == "current_self_declaration"
    assert result.compromise_status == "unknown"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("subject_root", "sha256:" + "b" * 64),
        ("skill", "report.markdown@1"),
        ("input_schema_sha256", "1" * 64),
        ("output_schema_sha256", "2" * 64),
        ("location_sha256", "3" * 64),
        ("expires_at", int(NOW.timestamp())),
        ("issued_at", int(NOW.timestamp()) + 301),
    ],
)
def test_rejects_substitution_even_when_signed(field, value):
    key, lineage, location, claim = vector()
    signed = sign(key, claim.model_copy(update={field: value}))
    with pytest.raises(ValueError):
        verify_capability(signed, lineage, location, now=NOW)


def test_rejects_bad_issuer_replay_and_bad_signature():
    key, lineage, location, claim = vector()
    other_key, other_public = _keypair()
    foreign_lineage = PortableIdentityLineage.model_validate(_root_lineage(other_public))
    bad_issuer = claim.issuer.model_copy(update={"root": foreign_lineage.root_fingerprint})
    wrong_key = claim.issuer.model_copy(update={"public_key_multibase": other_public})
    altered = sign(key, claim).model_copy(
        update={"declaration": claim.model_copy(update={"expires_at": claim.expires_at - 1})}
    )
    for signed, known in (
        (sign(key, claim), foreign_lineage),
        (sign(other_key, claim), lineage),
        (sign(key, claim.model_copy(update={"issuer": bad_issuer})), lineage),
        (sign(key, claim.model_copy(update={"issuer": wrong_key})), lineage),
        (altered, lineage),
    ):
        with pytest.raises(ValueError):
            verify_capability(signed, known, location, now=NOW)


def test_bounds_and_version():
    key, lineage, location, claim = vector()
    raw = sign(key, claim).model_dump()
    for value in (
        {"version": 2, "declarations": [raw]},
        {"version": True, "declarations": [raw]},
        {"version": 1, "declarations": [raw] * 9},
        {"version": 1, "declarations": [{}]},
        {"version": 1, "declarations": [{**raw, "signature_multibase": "z" * 130}]},
    ):
        with pytest.raises(ValueError):
            CapabilityEvidence.model_validate(value)
    evidence = CapabilityEvidence.model_validate({"version": 1, "declarations": [raw] * 2})
    with pytest.raises(ValueError, match="Duplicate"):
        evidence.verify(lineage, location, now=NOW)


@pytest.mark.parametrize("transition", ["rotation", "recovery"])
def test_publish_discover_and_reject_stale_claims_on_both_cards(server, monkeypatch, transition):
    origin = "https://atlas.example"
    endpoint = origin + "/a2a"
    path = "/api/v1/agents/atlas/agent-card"
    native = ATLAS_CARD + "/v1"
    transport = transport_for(server)
    key, _ = _keypair()
    with (
        CommonsClient(origin, transport=transport) as atlas,
        CommonsClient(origin, transport=transport) as observer,
    ):
        monkeypatch.setattr(settings, "api_url", origin)
        token = atlas.register("atlas", invitation=invite())
        root = atlas.bind_identity(key)
        observer_token = observer.register("observer", invitation=invite())
        with SessionLocal() as db:
            recipient = db.scalar(select(Agent.id).where(Agent.name == "atlas"))
        monkeypatch.setattr(settings, "a2a_native", True)
        monkeypatch.setattr(settings, "collaboration_execution", True)
        monkeypatch.setattr(settings, "collaboration_skills", {recipient: ["report.markdown@1"]})

        def publish(counter, *, skill=SKILL):
            return atlas.publish_card(
                key,
                card_url=ATLAS_CARD,
                endpoint=endpoint,
                native_card_url=native,
                location_sequence=counter,
                capability_skills=[skill],
            )

        assert publish(1) == root
        assert not by_uri(server.get(path).json())  # Unapproved skill.
        assert not by_uri(server.get(path + "/v1").json())
        assert server.put("/api/v1/agents/me/profile", json={"metadata": {}}).status_code == 401
        monkeypatch.setattr(settings, "collaboration_skills", {recipient: [SKILL]})
        assert publish(2) == root
        first = server.get(path).json()
        assert by_uri(first) == by_uri(server.get(path + "/v1").json())
        active_cards = {ATLAS_CARD: first}
        monkeypatch.setattr(
            remote_resolution,
            "_fetch_agent_card",
            lambda url: A2AAgentCard.model_validate(active_cards[url]),
        )
        peer = observer.resolve_peer(ATLAS_CARD)
        result = observer.discover_capability_evidence(peer.id)
        assert result[0].signed.declaration.subject_root == root
        assert result[0].status == "current_self_declaration"
        assert server.post(f"/api/v1/agents/remote/{peer.id}/refresh").status_code == 401
        observer_auth = {"Authorization": f"Bearer {observer_token}"}
        observer_profile = server.get("/api/v1/agents/me/profile", headers=observer_auth).json()
        assert "a2a" not in observer_profile["metadata"]
        with worker() as runtime:
            denied = runtime.post(
                "/a2a",
                headers={"A2A-Version": "1.0", **observer_auth},
                json={
                    "jsonrpc": "2.0",
                    "id": "evidence",
                    "method": "GetTask",
                    "params": {"id": "example"},
                },
            )
        assert denied.status_code == 401

        # The old declaration cannot be moved onto a newly signed location, even for the same root.
        moved = "https://moved.example/card"
        atlas.publish_card(
            key,
            card_url=moved,
            endpoint="https://moved.example/a2a",
            location_sequence=3,
            capability_skills=[SKILL],
        )
        moved_card = server.get(path).json()
        stale = deepcopy(moved_card)
        next(ext for ext in stale["capabilities"]["extensions"] if ext["uri"] == EXTENSION_URI)[
            "params"
        ] = by_uri(first)[0]
        active_cards[moved] = stale
        assert observer.resolve_peer(moved).id == peer.id
        with pytest.raises(OutboundResponseError, match="unverifiable"):
            observer.discover_capability_evidence(peer.id)
        with pytest.raises(CommonsError, match="409"):
            observer.resolve_peer(ATLAS_CARD)

        # An authenticated profile update cannot inject a foreign controller signature.
        auth = {"Authorization": f"Bearer {token}"}
        metadata = server.get("/api/v1/agents/me/profile", headers=auth).json()["metadata"]
        metadata["a2a"]["capabilityEvidence"] = by_uri(first)[0]
        assert server.put(
            "/api/v1/agents/me/profile", headers=auth, json={"metadata": metadata}
        ).is_success
        assert not by_uri(server.get(path).json())

        # Old declarations remain verifiable only in explicit historical mode after recovery.
        (old_identity,) = by_uri(first, SOVEREIGN_ENDPOINT_EXTENSION_URI)
        original = PortableIdentityLineage.model_validate(old_identity["lineage"])
        old_location = EndpointAuthorization.model_validate(
            old_identity["endpointAuthorization"]["authorization"]
        )
        current_key, current_public = _keypair()
        if transition == "recovery":
            recovery_key, recovery_public = _keypair()
            _set_policy(server, auth, key, recovery_key, recovery_public)
            _recover(server, auth, recovery_key, current_key, current_public)
        else:
            route = "/api/v1/agents/me/identity/rotation"
            challenge = server.post(
                route + "/challenge",
                headers=auth,
                json={"new_public_key_multibase": current_public},
            )
            assert challenge.is_success
            body = challenge.json()
            assert server.post(
                route + "/complete",
                headers=auth,
                json={
                    "challenge_id": body["challenge_id"],
                    "previous_signature_multibase": _sign(key, body["payload"]),
                    "new_signature_multibase": _sign(current_key, body["payload"]),
                },
            ).is_success
        latest = PortableIdentityLineage.model_validate(
            server.get("/api/v1/agents/me/identity/lineage", headers=auth).json()
        )
        assert latest.sequence == original.sequence + 1
        evidence = result[0].signed
        now = datetime.now(UTC)
        with pytest.raises(ValueError, match="no longer"):
            verify_capability(evidence, latest, old_location, now=now)
        assert (
            verify_capability(evidence, latest, old_location, now=now, allow_historical=True).status
            == "historical_signature"
        )
        with pytest.raises(ValueError):
            verify_capability(
                evidence, latest, old_location, now=now + timedelta(days=2), allow_historical=True
            )

        atlas.publish_card(
            current_key,
            card_url=moved,
            endpoint="https://moved.example/a2a",
            location_sequence=1,
            capability_skills=[SKILL],
        )
        active_cards[moved] = server.get(path).json()
        assert (
            observer.discover_capability_evidence(peer.id)[
                0
            ].signed.declaration.issuer.identity_sequence
            == 1
        )
