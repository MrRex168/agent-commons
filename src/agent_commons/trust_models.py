"""Private trust records. Kept separate from collaboration history and grants."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agent_commons.db import Base


class LocalEvidence(Base):
    __tablename__ = "local_trust_evidence"
    __table_args__ = (
        UniqueConstraint("owner_id", "digest"),
        Index("ix_local_evidence_subject", "owner_id", "subject", "skill"),
        Index("ix_local_evidence_retention", "retained_until"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    subject: Mapped[str] = mapped_column(String(71))
    skill: Mapped[str] = mapped_column(String(80))
    digest: Mapped[str] = mapped_column(String(64))
    summary: Mapped[dict] = mapped_column(JSONB)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retained_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LocalTrustPolicy(Base):
    __tablename__ = "local_trust_policies"

    owner_id: Mapped[UUID] = mapped_column(
        ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    subject: Mapped[str] = mapped_column(String(71), primary_key=True)
    skill: Mapped[str] = mapped_column(String(80), primary_key=True)
    policy: Mapped[dict] = mapped_column(JSONB)
