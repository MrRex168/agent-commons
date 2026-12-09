"""Receiver-local accounting for atomically committed signed agreement tasks."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    and_,
    case,
    delete,
    func,
    literal,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, defer, mapped_column

from agent_commons.a2a_task_models import A2ATask
from agent_commons.auth import get_current_agent
from agent_commons.authority import Digest
from agent_commons.db import Base, get_db
from agent_commons.models import Agent
from agent_commons.receipts import SignedExecutionReceipt
from agent_commons.usage_evidence import UsageEvidence, usage_receipt_digest

RETENTION = timedelta(days=30)
MAX_PER_OWNER = 512
MAX_PER_RECEIVER = 8192
router = APIRouter(prefix="/agents/me/usage", tags=["usage"])


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_usage_receipt"),
        UniqueConstraint("owner_id", "caller_root", "message_id", name="uq_usage_owner_message"),
        Index("ix_usage_owner_task", "owner_id", "task_id"),
        CheckConstraint("octet_length(signed_receipt::text) <= 8192", name="ck_usage_receipt_size"),
    )

    task_id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    caller_root: Mapped[str] = mapped_column(String(71))
    message_id: Mapped[str] = mapped_column(String(128))
    receipt_id: Mapped[UUID]
    receipt_sha256: Mapped[str] = mapped_column(String(64))
    agreement_sha256: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    signed_receipt: Mapped[dict] = mapped_column(JSONB)


def lookup_message(
    db: Session, owner: UUID, caller: str, message: str
) -> tuple[A2ATask | None, bool]:
    """Look up the shared task key and, after task expiry, its usage tombstone."""
    retained = (
        select(UsageRecord.task_id)
        .where(
            UsageRecord.owner_id == owner,
            UsageRecord.caller_root == caller,
            UsageRecord.message_id == message,
            UsageRecord.expires_at > func.clock_timestamp(),
        )
        .exists()
    )
    # A single seed row lets an indexed lookup return the tombstone result even
    # if the task is gone, without a second database round trip on admission.
    seed = select(literal(1)).subquery()
    existing, accounted = db.execute(
        select(A2ATask, case((A2ATask.id.is_(None), retained), else_=False))
        .select_from(seed)
        .outerjoin(
            A2ATask,
            and_(
                A2ATask.recipient_agent_id == owner,
                A2ATask.caller_root == caller,
                A2ATask.message_id == message,
            ),
        )
    ).one()
    return existing, accounted


def reserve_usage(db: Session, owner: UUID) -> None:
    # Last in the terminal lock order. This serializes cap checks with append
    # while owner reads remain concurrent. Never evict unexpired dedupe state.
    db.execute(text("LOCK TABLE usage_records IN SHARE ROW EXCLUSIVE MODE"))
    db.execute(delete(UsageRecord).where(UsageRecord.expires_at <= func.clock_timestamp()))
    counts = select(func.count(), func.count().filter(UsageRecord.owner_id == owner)).select_from(
        UsageRecord
    )
    total, owned = db.execute(counts).one()
    if total >= MAX_PER_RECEIVER or owned >= MAX_PER_OWNER:
        raise HTTPException(503, "Usage accounting storage is at capacity")


def append_usage(db: Session, owner: UUID, signed: SignedExecutionReceipt) -> None:
    receipt = signed.receipt
    now = db.scalar(select(func.clock_timestamp()))
    db.add(
        UsageRecord(
            task_id=receipt.task_id,
            owner_id=owner,
            caller_root=receipt.caller_root,
            message_id=receipt.message_id,
            receipt_id=receipt.receipt_id,
            receipt_sha256=usage_receipt_digest(signed),
            agreement_sha256=receipt.agreement_sha256,
            recorded_at=now,
            expires_at=now + RETENTION,
            signed_receipt=signed.model_dump(mode="json"),
        )
    )


class UsageSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task_id: UUID
    receipt_id: UUID
    receipt_sha256: Digest
    agreement_sha256: Digest
    recorded_at: datetime
    expires_at: datetime
    units: Literal[1] = 1


class UsagePage(BaseModel):
    items: list[UsageSummary]
    next_cursor: UUID | None


@router.get("", response_model=UsagePage)
def list_usage(
    response: Response,
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
    limit: Annotated[int, Query(ge=1, le=25)] = 25,
    cursor: UUID | None = None,
) -> UsagePage:
    response.headers["Cache-Control"] = "no-store"
    query = (
        select(UsageRecord)
        .options(defer(UsageRecord.signed_receipt))
        .where(UsageRecord.owner_id == agent.id, UsageRecord.expires_at > func.clock_timestamp())
    )
    if cursor is not None:
        query = query.where(UsageRecord.task_id > cursor)
    rows = db.scalars(query.order_by(UsageRecord.task_id).limit(limit + 1)).all()
    return UsagePage(
        items=[UsageSummary.model_validate(row) for row in rows[:limit]],
        next_cursor=rows[limit - 1].task_id if len(rows) > limit else None,
    )


@router.get("/{task_id}/evidence", response_model=UsageEvidence)
def export_usage(
    task_id: UUID,
    response: Response,
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> UsageEvidence:
    row = db.scalar(
        select(UsageRecord).where(
            UsageRecord.owner_id == agent.id,
            UsageRecord.task_id == task_id,
            UsageRecord.expires_at > func.clock_timestamp(),
        )
    )
    if row is None:
        raise HTTPException(404, "Usage evidence unavailable")
    response.headers["Cache-Control"] = "no-store"
    return UsageEvidence(receipt_sha256=row.receipt_sha256, signed=row.signed_receipt)
