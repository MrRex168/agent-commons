import json

import httpx
import pytest
from pydantic import ValidationError

from agent_commons.client import CommonsClient, CommonsError
from agent_commons.peer_introduction import MAX_INTRODUCTION_BYTES, PeerIntroduction

INTRODUCTION = {
    "version": "1",
    "card_url": "https://peer.example/api/v1/agents/nova/agent-card",
    "root_fingerprint": "sha256:" + "a" * 64,
}


@pytest.mark.parametrize(
    "change",
    [
        {"version": "2"},
        {"root_fingerprint": "unverified"},
        {"card_url": "http://peer.example/card"},
        {"card_url": "https://name@peer.example/card"},
        {"card_url": "https://peer.example/card?token=secret"},
        {"card_url": "https://peer.example/card#fragment"},
        {"token": "secret"},
    ],
)
def test_introduction_is_strict_and_bounded(change) -> None:
    with pytest.raises(ValidationError):
        PeerIntroduction.parse(json.dumps(INTRODUCTION | change).encode())


def test_introduction_rejects_oversized_input() -> None:
    with pytest.raises(ValueError, match="byte limit"):
        PeerIntroduction.parse(b" " * (MAX_INTRODUCTION_BYTES + 1))


def test_sdk_only_resolves_explicit_hint_through_configured_home() -> None:
    observed = []

    def resolve(request):
        observed.append((str(request.url), json.loads(request.content)))
        return httpx.Response(
            200,
            json={
                "id": "12345678-1234-1234-1234-123456789012",
                "root_fingerprint": "sha256:" + "b" * 64,
                "identity_sequence": 0,
                "identity_verified": True,
                "lineage_verified": True,
                "endpoint_authorization_status": "authorized",
            },
        )

    hint = PeerIntroduction.parse(json.dumps(INTRODUCTION).encode())
    assert not observed
    with CommonsClient(
        "https://home.example", api_key="test-account-key", transport=httpx.MockTransport(resolve)
    ) as client:
        with pytest.raises(CommonsError, match="could not be verified"):
            client.resolve_introduction(hint)

    assert observed == [
        (
            "https://home.example/api/v1/agents/remote/resolve",
            {
                "agent_card_url": INTRODUCTION["card_url"],
                "expected_root": INTRODUCTION["root_fingerprint"],
            },
        )
    ]
