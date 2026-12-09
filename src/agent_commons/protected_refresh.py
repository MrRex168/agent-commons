"""Operator-bound, live status-gated refresh on a caller's home instance."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import base58
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent_commons import grant_status, outbound_https
from agent_commons.auth import get_current_agent
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.models import Agent
from agent_commons.peer_models import ProtectedRefreshBinding, ProtectedRefreshSlot
from agent_commons.peer_protocol import https_audience
from agent_commons.preview_limits import (
    consume_refresh_binding,
    consume_refresh_shared,
    quota_exceeded,
    shard,
)
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.remote_resolution import _fetch_agent_card, _profile, _store_reference

router = APIRouter(prefix="/api/v1/peers")
LEASE = timedelta(seconds=25)


def _deny():
    return HTTPException(403, "Protected refresh unavailable")


def _key() -> Ed25519PrivateKey:
    # Reuse the credential reader's ownership, permission and no-symlink checks.
    from pathlib import Path

    from agent_commons.cli import _read
    from agent_commons.client import CommonsError

    try:
        return Ed25519PrivateKey.from_private_bytes(
            _read(Path(settings.experimental_refresh_key_file))
        )
    except (OSError, ValueError, CommonsError):
        raise HTTPException(503, "Protected refresh signing unavailable") from None


def enroll(
    db: Session,
    *,
    caller: UUID,
    reference: UUID,
    grant: UUID,
    handle: UUID,
    recipient: UUID,
    audience: str,
) -> UUID:
    """Only an operator can provision a binding; all egress URLs come from verified state."""
    if not settings.experimental_refresh_key_file or https_audience(audience) != audience:
        raise _deny()
    _key()
    root, caller_location = grant_status.published_location(db, caller, settings.api_url)
    remote = db.get(RemoteAgentReference, reference, with_for_update=True)
    if (
        remote is None
        or remote.endpoint_status() != "authorized"
        or not remote.location_digest
        or remote.a2a_url != audience + "/a2a"
        or not remote.card_url.startswith(audience + "/")
    ):
        raise _deny()
    binding = ProtectedRefreshBinding(
        id=uuid4(),
        caller_id=caller,
        reference_id=reference,
        grant_id=grant,
        handle=handle,
        recipient=recipient,
        caller_root=root,
        caller_location_digest=caller_location,
        home=settings.api_url,
        audience=audience,
        location_digest=remote.location_digest,
    )
    db.add(binding)
    return binding.id


def _context(db: Session, caller: UUID, binding: UUID, grant: UUID):
    record = db.get(ProtectedRefreshBinding, binding, populate_existing=True)
    if (
        record is None
        or record.grant_id != grant
        or record.caller_id != caller
        or record.home != settings.api_url
    ):
        raise _deny()
    if grant_status.published_location(db, caller, record.home) != (
        record.caller_root,
        record.caller_location_digest,
    ):
        raise _deny()
    remote = db.get(RemoteAgentReference, record.reference_id, populate_existing=True)
    if (
        remote is None
        or remote.endpoint_status() != "authorized"
        or record.location_digest != remote.location_digest
        or remote.a2a_url != record.audience + "/a2a"
        or not remote.card_url.startswith(record.audience + "/")
    ):
        raise _deny()
    return record, remote


def _reserve(db: Session, binding: ProtectedRefreshBinding, owner: UUID):
    consume_refresh_binding(
        db,
        binding.id,
        minute=settings.experimental_refresh_caller_per_minute,
        second=settings.experimental_refresh_caller_per_second,
    )
    # Keep the existing bounded key space for shared budgets.
    quotas = []
    for key in (
        f"caller:{shard(str(binding.caller_id))}",
        f"origin:{shard(binding.audience)}",
        "home",
    ):
        shared = key.startswith("origin:") or key == "home"
        minute = (
            settings.experimental_refresh_home_per_minute
            if shared
            else settings.experimental_refresh_caller_per_minute
        )
        second = (
            settings.experimental_refresh_home_per_second
            if shared
            else settings.experimental_refresh_caller_per_second
        )
        quotas.extend(
            ((f"protected:{key}:minute", minute, 60), (f"protected:{key}:second", second, 1))
        )
    consume_refresh_shared(db, quotas)
    now = db.scalar(select(func.clock_timestamp()))
    slot = db.scalar(
        select(ProtectedRefreshSlot)
        .where(
            ProtectedRefreshSlot.id < settings.experimental_refresh_slots,
            or_(ProtectedRefreshSlot.expires_at.is_(None), ProtectedRefreshSlot.expires_at <= now),
        )
        .order_by(ProtectedRefreshSlot.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if slot is None:
        raise quota_exceeded(1)
    slot.owner = owner
    slot.expires_at = now + LEASE
    return slot.id, slot.expires_at


def _status(binding: ProtectedRefreshBinding, key: Ed25519PrivateKey, deadline: datetime) -> None:
    nonce = uuid4()
    stamp = int(datetime.now(UTC).timestamp())
    association = grant_status.GrantAssociation(
        grant_id=binding.grant_id,
        recipient=binding.recipient,
        caller_root=binding.caller_root,
        location_digest=binding.location_digest,
        caller_location_digest=binding.caller_location_digest,
    )
    payload = grant_status.signing_payload(
        binding.handle, binding.home, binding.audience, stamp, nonce, association
    )
    signature = "z" + base58.b58encode(key.sign(payload.encode())).decode("ascii")
    outbound_https.request(
        binding.audience + grant_status.PATH,
        body=b"",
        response_limit=0,
        valid_until=deadline,
        status_headers=(
            f"Authorization: GrantStatus {binding.handle}",
            f"Grant-Status-Time: {stamp}",
            f"Grant-Status-Nonce: {nonce}",
            f"Grant-Status-Proof: {signature}",
            f"Grant-Status-Grant: {association.grant_id}",
            f"Grant-Status-Recipient: {association.recipient}",
            f"Grant-Status-Caller: {association.caller_root}",
            f"Grant-Status-Location: {association.location_digest}",
            f"Grant-Status-Caller-Location: {association.caller_location_digest}",
        ),
    )


@router.post("/protected-refresh/{binding}/{grant}", include_in_schema=False)
def refresh(binding: UUID, grant: UUID, caller: Agent = Depends(get_current_agent)):
    if not settings.experimental_refresh_key_file:
        raise HTTPException(404, "Protected refresh unavailable")
    key = _key()
    owner = uuid4()
    reservation = None
    try:
        with SessionLocal.begin() as db:
            db.execute(text("SET LOCAL statement_timeout = '1s'"))
            db.execute(text("SET LOCAL lock_timeout = '250ms'"))
            record, remote = _context(db, caller.id, binding, grant)
            obj = ProtectedRefreshBinding(
                **{
                    column.name: getattr(record, column.name)
                    for column in ProtectedRefreshBinding.__table__.columns
                }
            )
            url = remote.card_url
            reference = remote.id
            slot, deadline = _reserve(db, record, owner)
        reservation = slot
        _status(obj, key, deadline)
        card = _fetch_agent_card(url, deadline=deadline)
        with SessionLocal() as db:
            db.execute(text("SET LOCAL statement_timeout = '2s'"))
            _store_reference(url, card, db, expected_id=reference)
            current_binding, current = _context(db, caller.id, binding, grant)
            if datetime.now(UTC) >= deadline:
                raise HTTPException(503, "Protected refresh unavailable")
            return _profile(current).model_dump(mode="json") | {
                "caller_root": current_binding.caller_root,
            }
    except outbound_https.UnexpectedStatus as exc:
        if exc.status == 429:
            raise quota_exceeded(1) from None
        if exc.status >= 500:
            raise HTTPException(503, "Protected refresh unavailable") from None
        raise _deny() from None
    except ValueError:
        raise _deny() from None
    except (outbound_https.TransferError, SQLAlchemyError):
        raise HTTPException(503, "Protected refresh unavailable") from None
    finally:
        if reservation is not None:
            try:
                with SessionLocal.begin() as db:
                    db.execute(text("SET LOCAL statement_timeout = '1s'"))
                    db.execute(
                        update(ProtectedRefreshSlot)
                        .where(
                            ProtectedRefreshSlot.id == reservation,
                            ProtectedRefreshSlot.owner == owner,
                        )
                        .values(owner=None, expires_at=None)
                    )
            except SQLAlchemyError:
                # Database-time expiry makes abandoned leases recoverable.
                pass
