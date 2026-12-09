"""Authoritative, transactional preview quota buckets."""

from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Interval,
    String,
    case,
    func,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column

from agent_commons.db import Base, SessionLocal
from agent_commons.peer_models import GrantStatusCounter, PeerGrant, ProtectedRefreshCounter


class PreviewQuota(Base):
    __tablename__ = "preview_quotas"
    __table_args__ = (
        CheckConstraint(
            "bucket NOT LIKE 'grant-status-grant:%'", name="ck_preview_quotas_no_legacy_status"
        ),
    )

    bucket: Mapped[str] = mapped_column(String(80), primary_key=True)
    timestamps: Mapped[list[datetime]] = mapped_column(ARRAY(DateTime(timezone=True)))


def shard(value: str) -> int:
    # Fixed key space even if clients can change addresses or account IDs.
    return sha256(value.encode()).digest()[0]


def _timeouts(db: Session) -> None:
    db.execute(text("SET LOCAL statement_timeout = '1s'"))
    db.execute(text("SET LOCAL lock_timeout = '250ms'"))


def _consume(db: Session, bucket: str, limit: int, seconds: float) -> None:
    _timeouts(db)
    row = db.get(PreviewQuota, bucket, with_for_update=True)
    if row is None:
        db.execute(
            insert(PreviewQuota).values(bucket=bucket, timestamps=[]).on_conflict_do_nothing()
        )
        row = db.get(PreviewQuota, bucket, with_for_update=True)
    now = db.scalar(select(func.clock_timestamp()))
    row.timestamps = [*_window(row.timestamps, now, limit, seconds), now]
    db.flush()


def _window(timestamps: list[datetime], now: datetime, limit: int, seconds: float):
    cutoff = now - timedelta(seconds=seconds)
    recent = [stamp for stamp in timestamps if stamp > cutoff]
    if len(recent) >= limit:
        raise quota_exceeded((min(recent) - cutoff).total_seconds())
    return recent


def consume_refresh_binding(db: Session, binding_id: UUID, *, minute: int, second: int) -> None:
    """Charge both exact-binding windows in the caller's admission transaction."""
    _timeouts(db)
    counter = db.get(
        ProtectedRefreshCounter, binding_id, with_for_update=True, populate_existing=True
    )
    if counter is None:
        db.execute(
            insert(ProtectedRefreshCounter)
            .values(binding_id=binding_id, timestamps=[])
            .on_conflict_do_nothing()
        )
        counter = db.get(
            ProtectedRefreshCounter, binding_id, with_for_update=True, populate_existing=True
        )
    now = db.scalar(select(func.clock_timestamp()))
    recent = _window(counter.timestamps, now, minute, 60)
    _window(recent, now, second, 1)
    counter.timestamps = [*recent, now]
    db.flush()


def quota_exceeded(seconds: float) -> HTTPException:
    return HTTPException(
        429, "Preview request rate exceeded", headers={"Retry-After": str(max(1, ceil(seconds)))}
    )


def consume(
    bucket: str,
    limit: int,
    seconds: float,
    *,
    db: Session | None = None,
) -> None:
    try:
        if db is not None:
            _consume(db, bucket, limit, seconds)
        else:
            with SessionLocal.begin() as session:
                _consume(session, bucket, limit, seconds)
    except SQLAlchemyError:
        raise HTTPException(503, "Preview admission is unavailable") from None


def consume_refresh_shared(db: Session, quotas: list[tuple[str, int, int]]) -> None:
    """Lock existing home buckets in admission order and batch their updates."""
    keys = [key for key, _, _ in quotas]
    present = select(func.count()).select_from(PreviewQuota).where(PreviewQuota.bucket.in_(keys))
    # Cold buckets must use the ordered insert path. The count and lock query
    # share a snapshot, so the fallback does not lock only a suffix of the list.
    rows = db.scalars(
        select(PreviewQuota)
        .where(PreviewQuota.bucket.in_(keys), present.scalar_subquery() == len(keys))
        .order_by(case({key: index for index, key in enumerate(keys)}, value=PreviewQuota.bucket))
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if not rows:
        for key, limit, seconds in quotas:
            consume(key, limit, seconds, db=db)
        return
    if [row.bucket for row in rows] != keys:
        raise HTTPException(503, "Preview admission is unavailable")
    # Sample PostgreSQL after acquiring all locks. Every bucket evaluates its
    # existing rolling window against the same instant.
    now = db.scalar(select(func.clock_timestamp()))
    for row, (_, limit, seconds) in zip(rows, quotas, strict=True):
        row.timestamps = [*_window(row.timestamps, now, limit, seconds), now]
    db.flush()


def consume_grant_status(db: Session, grant_id: UUID) -> None:
    """Charge one grant's rolling status window in the shared-quota transaction."""
    _timeouts(db)
    # Acquire the parent before the counter, matching FK cascade deletion.
    # The status authorization transaction runs separately after quota commit.
    parent = db.scalar(
        select(PeerGrant.id)
        .where(PeerGrant.id == grant_id)
        .with_for_update(read=True, key_share=True)
    )
    if parent is None:
        raise HTTPException(403, "Grant status unavailable")
    counter = db.get(GrantStatusCounter, grant_id, with_for_update=True, populate_existing=True)
    if counter is None:
        db.execute(
            insert(GrantStatusCounter)
            .values(grant_id=grant_id, timestamps=[])
            .on_conflict_do_nothing()
        )
        counter = db.get(GrantStatusCounter, grant_id, with_for_update=True, populate_existing=True)
    now = db.scalar(select(func.clock_timestamp()))
    counter.timestamps = [*_window(counter.timestamps, now, 4, 1), now]
    db.flush()


def _consume_grant(db: Session, grant_id: UUID, rate: float, burst: int) -> None:
    """Atomically advance a grant's theoretical arrival time."""
    interval = timedelta(seconds=1 / rate)
    now = func.clock_timestamp()
    _timeouts(db)
    admitted = db.scalar(
        update(PeerGrant)
        .where(
            PeerGrant.id == grant_id,
            PeerGrant.expires_at > now,
            PeerGrant.revoked_at.is_(None),
            func.coalesce(PeerGrant.rate_next_at, now)
            <= now + literal((burst - 1) * interval, Interval()),
        )
        .values(rate_next_at=func.greatest(PeerGrant.rate_next_at, now) + interval)
        .returning(PeerGrant.id)
    )
    if admitted is None:
        raise quota_exceeded(interval.total_seconds())


def consume_grant(grant_id: UUID, rate: float, burst: int, *, db: Session | None = None) -> None:
    try:
        if db is not None:
            _consume_grant(db, grant_id, rate, burst)
        else:
            with SessionLocal.begin() as session:
                _consume_grant(session, grant_id, rate, burst)
    except SQLAlchemyError:
        raise HTTPException(503, "Preview admission is unavailable") from None
