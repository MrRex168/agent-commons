from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agent_commons.db import Base


class A2ATask(Base):
    __tablename__ = "a2a_tasks"
    __table_args__ = (
        CheckConstraint(
            "(authority_digest IS NULL AND (skill IS NULL OR skill NOT LIKE 'v3:%')) OR "
            "(authority_digest IS NOT NULL AND authority_digest ~ '^[0-9a-f]{64}$' "
            "AND skill IS NOT NULL AND skill LIKE 'v3:%' AND grant_id IS NOT NULL)",
            name="ck_a2a_tasks_authority",
        ),
        Index("ix_a2a_task_claim", "state", "deadline", "id"),
        Index("ix_a2a_task_owner_updated", "caller_root", "recipient_agent_id", "updated_at", "id"),
        UniqueConstraint(
            "caller_root", "recipient_agent_id", "message_id", name="uq_a2a_task_peer_message"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    caller_root: Mapped[str] = mapped_column(String(71))
    recipient_agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    message_id: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        onupdate=func.clock_timestamp(),
    )

    skill: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(16))
    task_input: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[UUID | None]
    grant_id: Mapped[UUID | None]
    authority_digest: Mapped[str | None] = mapped_column(String(64))
    required_agreement_digest: Mapped[str | None] = mapped_column(String(64))
    execution_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    account_usage: Mapped[bool] = mapped_column(server_default=false())
    receipt_candidate: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
