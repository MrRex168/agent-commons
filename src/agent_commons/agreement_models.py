"""Private agreement history and its receiver-local head."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agent_commons.db import Base


class AgreementRevision(Base):
    __tablename__ = "agreement_revisions"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "digest"),
        sa.CheckConstraint("revision > 0", name="ck_agreement_revision_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(document) = 'object' AND octet_length(document::text) <= 8192",
            name="ck_agreement_document",
        ),
        sa.CheckConstraint(
            """(accepted_at IS NULL AND service IS NULL)
            OR (accepted_at IS NOT NULL AND service IS NOT NULL AND
                jsonb_typeof(service) = 'object' AND octet_length(service::text) <= 8192)""",
            name="ck_agreement_revision_service",
        ),
    )

    owner_id: Mapped[UUID] = mapped_column(sa.ForeignKey("agents.id"), primary_key=True)
    agreement_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(sa.String(64))
    document: Mapped[dict] = mapped_column(JSONB)
    service: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    accepted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class AgreementHead(Base):
    __tablename__ = "agreement_heads"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["owner_id", "agreement_id", "revision"],
            [
                "agreement_revisions.owner_id",
                "agreement_revisions.agreement_id",
                "agreement_revisions.revision",
            ],
            name="fk_agreement_head_revision",
        ),
        sa.CheckConstraint(
            "state IN ('accepted', 'active', 'revoked')", name="ck_agreement_head_state"
        ),
    )

    owner_id: Mapped[UUID] = mapped_column(sa.ForeignKey("agents.id"), primary_key=True)
    agreement_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int | None]
    state: Mapped[str] = mapped_column(sa.String(8))
    caller_reference_id: Mapped[UUID | None]
    caller_location_digest: Mapped[str | None] = mapped_column(sa.String(64))
    executor_card_url: Mapped[str | None] = mapped_column(sa.String(500))
    executor_location_digest: Mapped[str | None] = mapped_column(sa.String(64))
    rebind_required: Mapped[bool] = mapped_column(default=False)
