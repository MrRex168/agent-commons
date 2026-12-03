"""Receiver-side, proof-of-possession status for exact enrolled grants."""

import json
import re
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import delete, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.endpoint_authorization import SignedEndpointAuthorization
from agent_commons.identity_crypto import decode_ed25519_multikey, verify_identity_signature
from agent_commons.models import Agent, AgentCryptographicIdentity
from agent_commons.peer_enrollment import _now, _recheck, require_audience
from agent_commons.peer_models import GrantStatusCredential, PeerApproval, PeerGrant
from agent_commons.peer_protocol import Root, https_audience
from agent_commons.preview_limits import consume, shard
from agent_commons.profile_models import AgentStructuredProfile
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.rotation_models import AgentIdentityKeyState

PATH = "/api/v1/peers/grant-status"
CLOCK_WINDOW = 15
MAX_NONCES = 132
router = APIRouter()


class GrantAssociation(BaseModel):
    grant_id: UUID
    recipient: UUID
    caller_root: Root
    location_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    caller_location_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def signing_payload(
    credential: UUID,
    home: str,
    audience: str,
    stamp: int,
    nonce: UUID,
    association: GrantAssociation | None = None,
) -> str:
    values = [str(credential), home, audience, "POST", PATH, stamp, str(nonce)]
    if association is not None:
        values.extend(
            (
                str(association.grant_id),
                str(association.recipient),
                association.caller_root,
                association.location_digest,
                association.caller_location_digest,
            )
        )
    version = 2 if association is not None else 1
    return f"agent-commons/grant-status/v{version}\n" + json.dumps(values, separators=(",", ":"))


def _denied() -> HTTPException:
    return HTTPException(403, "Grant status unavailable")


def _enabled() -> bool:
    return settings.experimental_grant_status and settings.a2a_database_grants


def _bindings(db: Session, grant: PeerGrant, approval: PeerApproval, home: str) -> tuple[str, str]:
    now = _now(db)
    if (
        grant.revoked_at is not None
        or grant.expires_at <= now
        or approval.audience != settings.api_url
        or grant.authority != approval.authority
        or grant.skill_scopes != approval.skill_scopes
    ):
        raise _denied()

    _recheck(db, approval)
    caller = db.get(RemoteAgentReference, approval.reference_id, populate_existing=True)
    if (
        not caller.location_digest
        or str(httpx.URL(caller.card_url).copy_with(path="/", query=None)).rstrip("/") != home
    ):
        raise _denied()
    _, location = published_location(db, approval.recipient_agent_id, approval.audience)
    return caller.location_digest, location


def published_location(db: Session, agent_id: UUID, audience: str) -> tuple[str, str]:
    """Read the local controller and Card settings in one statement."""
    recipient = db.execute(
        select(
            Agent.name,
            AgentStructuredProfile.profile_data,
            AgentCryptographicIdentity,
            AgentIdentityKeyState,
        )
        .join(AgentStructuredProfile, AgentStructuredProfile.agent_id == Agent.id)
        .join(AgentCryptographicIdentity, AgentCryptographicIdentity.agent_id == Agent.id)
        .outerjoin(AgentIdentityKeyState, AgentIdentityKeyState.agent_id == Agent.id)
        .where(Agent.id == agent_id)
    ).one_or_none()
    if recipient is None:
        raise _denied()
    name, profile, identity, key_state = recipient
    config = profile.get("a2a") if isinstance(profile, dict) else None
    endpoint = audience + "/a2a"
    if (
        not isinstance(config, dict)
        or config.get("publishSovereignIdentity") is not True
        or config.get("url") != endpoint
        or config.get("preferredTransport", "JSONRPC") != "JSONRPC"
    ):
        raise _denied()
    proof = SignedEndpointAuthorization.model_validate(config.get("endpointAuthorization"))
    root = key_state.root_fingerprint if key_state else identity.fingerprint
    proof.verify(
        root=root,
        controller=(
            key_state.current_public_key_multibase if key_state else identity.public_key_multibase
        ),
        identity_sequence=key_state.sequence if key_state else 0,
        card_url=audience + f"/api/v1/agents/{name}/agent-card",
        a2a_url=endpoint,
        transport="JSONRPC",
        now=_now(db),
    )
    return root, proof.authorization.digest()


def issue_status_credential(db: Session, grant_id: UUID, home: str, home_key: str) -> UUID:
    """Operator only. Install the home public key out of band."""
    if not _enabled() or https_audience(home) != home or not 2 <= len(home_key) <= 128:
        raise _denied()
    decode_ed25519_multikey(home_key)
    approval_id = db.scalar(select(PeerGrant.approval_id).where(PeerGrant.id == grant_id))
    if approval_id is None:
        raise _denied()
    approval = db.get(PeerApproval, approval_id, with_for_update=True, populate_existing=True)
    grant = db.get(PeerGrant, grant_id, with_for_update=True, populate_existing=True)
    if approval is None or grant is None:
        raise _denied()
    caller_location, recipient_location = _bindings(db, grant, approval, home)
    previous = db.scalar(
        select(GrantStatusCredential).where(GrantStatusCredential.grant_id == grant_id)
    )
    if previous and (
        previous.invalidated
        or (previous.caller_location, previous.recipient_location)
        != (caller_location, recipient_location)
    ):
        raise _denied()
    credential_id = uuid4()
    db.execute(delete(GrantStatusCredential).where(GrantStatusCredential.grant_id == grant_id))
    db.add(
        GrantStatusCredential(
            id=credential_id,
            grant_id=grant_id,
            home=home,
            home_key=home_key,
            caller_location=caller_location,
            recipient_location=recipient_location,
            expires_at=grant.expires_at,
            invalidated=False,
            nonces={},
        )
    )
    return credential_id


def _header(request: Request, name: str, limit: int) -> str:
    values = request.headers.getlist(name)
    if len(values) != 1 or not 1 <= len(values[0]) <= limit:
        raise _denied()
    return values[0]


def _verify_request(
    db: Session,
    credential_id: UUID,
    stamp: int,
    nonce: UUID,
    signature: str,
    association: GrantAssociation | None,
):
    row = db.get(GrantStatusCredential, credential_id)
    if row is None or not verify_identity_signature(
        row.home_key,
        signing_payload(row.id, row.home, settings.api_url, stamp, nonce, association),
        signature,
    ):
        raise _denied()
    return row.grant_id


def _status(
    db: Session,
    credential_id: UUID,
    grant_id: UUID,
    stamp: int,
    nonce: UUID,
    association: GrantAssociation | None = None,
) -> bool:
    # Match the enrollment mutation lock order: approval, grant, then credential.
    approval_id = db.scalar(select(PeerGrant.approval_id).where(PeerGrant.id == grant_id))
    if approval_id is None:
        raise _denied()
    approval = db.get(PeerApproval, approval_id, with_for_update=True, populate_existing=True)
    grant = db.get(PeerGrant, grant_id, with_for_update=True, populate_existing=True)
    row = db.get(GrantStatusCredential, credential_id, with_for_update=True, populate_existing=True)
    now = _now(db)
    if (
        row is None
        or row.invalidated
        or row.grant_id != grant_id
        or grant is None
        or approval is None
        or row.expires_at <= now
        or abs(now.timestamp() - stamp) > CLOCK_WINDOW
    ):
        raise _denied()
    if association is not None and (
        association.grant_id != grant.id
        or association.recipient != approval.recipient_agent_id
        or association.caller_root != approval.caller_root
        or association.location_digest != row.recipient_location
        or association.caller_location_digest != row.caller_location
    ):
        raise _denied()
    nonces = {
        key: value for key, value in row.nonces.items() if value >= now.timestamp() - CLOCK_WINDOW
    }
    if str(nonce) in nonces or len(nonces) >= MAX_NONCES:
        raise _denied()
    if _bindings(db, grant, approval, row.home) != (row.caller_location, row.recipient_location):
        row.invalidated = True
        return False
    row.nonces = {**nonces, str(nonce): stamp}
    return True


@router.post(PATH, status_code=204, include_in_schema=False)
def grant_status(request: Request) -> Response:
    if not _enabled():
        raise HTTPException(404, "Grant status unavailable")
    require_audience(request)
    try:
        if request.headers.getlist("content-length") not in ([], ["0"]) or request.headers.getlist(
            "transfer-encoding"
        ):
            raise _denied()
        authorization = _header(request, "authorization", 48)
        stamp_text = _header(request, "grant-status-time", 10)
        if not authorization.startswith("GrantStatus ") or not re.fullmatch(
            r"[0-9]{10}", stamp_text
        ):
            raise _denied()
        credential_id = UUID(authorization.removeprefix("GrantStatus "))
        nonce = UUID(_header(request, "grant-status-nonce", 36))
        signature = _header(request, "grant-status-proof", 96)
        stamp = int(stamp_text)
        association = None
        if any(
            name in request.headers
            for name in (
                "grant-status-grant",
                "grant-status-recipient",
                "grant-status-caller",
                "grant-status-location",
                "grant-status-caller-location",
            )
        ):
            association = GrantAssociation(
                grant_id=UUID(_header(request, "grant-status-grant", 36)),
                recipient=UUID(_header(request, "grant-status-recipient", 36)),
                location_digest=_header(request, "grant-status-location", 64),
                caller_location_digest=_header(request, "grant-status-caller-location", 64),
                caller_root=TypeAdapter(Root).validate_python(
                    _header(request, "grant-status-caller", 71)
                ),
            )
        # Bound even forged-handle lookup work. This bucket is independent of A2A.
        consume("grant-status-ingress", 24, 1)
        with SessionLocal.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '1s'"))
            grant_id = _verify_request(db, credential_id, stamp, nonce, signature, association)
            consume(f"grant-status-grant:{shard(str(grant_id))}", 4, 1, db=db)
            consume("grant-status", 12, 1, db=db)
        with SessionLocal.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '1s'"))
            db.execute(text("SET LOCAL lock_timeout = '250ms'"))
            active = _status(db, credential_id, grant_id, stamp, nonce, association)
        if not active:
            raise _denied()
    except SQLAlchemyError:
        raise HTTPException(503, "Grant status unavailable") from None
    except (HTTPException, ValueError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code in (429, 503):
            raise
        raise _denied() from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
