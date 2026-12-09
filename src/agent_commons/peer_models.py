from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agent_commons.db import Base


class PeerApproval(Base):
    __tablename__ = "peer_approvals"
    __table_args__ = (
        sa.CheckConstraint(
            "authority IS NULL OR (skill_scopes IS NULL AND jsonb_typeof(authority) = 'object' "
            "AND octet_length(authority::text) <= 1024)",
            name="ck_peer_approvals_authority",
        ),
        sa.Index(
            "uq_peer_approval_legacy",
            "caller_root",
            "recipient_agent_id",
            unique=True,
            postgresql_where=sa.text("required_agreement_digest IS NULL"),
        ),
        sa.Index(
            "uq_peer_approval_agreement_digest",
            "caller_root",
            "recipient_agent_id",
            sa.text("(authority->>'agreement_sha256')"),
            unique=True,
            postgresql_where=sa.text("authority->>'agreement_sha256' IS NOT NULL"),
        ),
        sa.CheckConstraint(
            "required_agreement_digest IS NULL OR ("
            "required_agreement_digest ~ '^[0-9a-f]{64}$' AND "
            "required_agreement_digest IS NOT DISTINCT FROM authority->>'agreement_sha256')",
            name="ck_peer_required_agreement",
        ),
        sa.CheckConstraint("lifetime_hours BETWEEN 1 AND 24", name="ck_peer_grant_lifetime"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    reference_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("remote_agent_references.id", ondelete="CASCADE")
    )
    caller_root: Mapped[str] = mapped_column(sa.String(71))
    controller: Mapped[str] = mapped_column(sa.String(128))
    identity_sequence: Mapped[int]
    recipient_agent_id: Mapped[UUID] = mapped_column(sa.ForeignKey("agents.id", ondelete="CASCADE"))
    scopes: Mapped[list[str]] = mapped_column(JSONB)
    skill_scopes: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    authority: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    required_agreement_digest: Mapped[str | None] = mapped_column(sa.String(64))
    audience: Mapped[str] = mapped_column(sa.String(500))
    lifetime_hours: Mapped[int]
    issuance_pending: Mapped[bool]
    current_grant_id: Mapped[UUID | None]
    challenge_id: Mapped[UUID | None]
    challenge_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class PeerGrant(Base):
    __tablename__ = "peer_grants"
    __table_args__ = (
        sa.CheckConstraint(
            "authority IS NULL OR (skill_scopes IS NULL AND jsonb_typeof(authority) = 'object' "
            "AND octet_length(authority::text) <= 1024)",
            name="ck_peer_grants_authority",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    approval_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("peer_approvals.id", ondelete="CASCADE"), index=True
    )
    token_digest: Mapped[str] = mapped_column(sa.String(64), unique=True)
    skill_scopes: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    authority: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    issued_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    rate_next_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class GrantStatusCredential(Base):
    __tablename__ = "grant_status_credentials"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    grant_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("peer_grants.id", ondelete="CASCADE"), unique=True
    )
    home: Mapped[str] = mapped_column(sa.String(500))
    home_key: Mapped[str] = mapped_column(sa.String(128))
    caller_location: Mapped[str] = mapped_column(sa.String(64))
    recipient_location: Mapped[str] = mapped_column(sa.String(64))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    invalidated: Mapped[bool]
    nonces: Mapped[dict[str, int]] = mapped_column(JSONB)


class GrantStatusCounter(Base):
    __tablename__ = "grant_status_counters"
    __table_args__ = (
        sa.CheckConstraint("cardinality(timestamps) <= 4", name="ck_grant_status_counter_bound"),
    )

    grant_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("peer_grants.id", ondelete="CASCADE"), primary_key=True
    )
    timestamps: Mapped[list[datetime]] = mapped_column(ARRAY(sa.DateTime(timezone=True)))


class ProtectedRefreshBinding(Base):
    __tablename__ = "protected_refresh_bindings"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    caller_id: Mapped[UUID] = mapped_column(sa.ForeignKey("agents.id", ondelete="CASCADE"))
    reference_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("remote_agent_references.id", ondelete="CASCADE")
    )
    grant_id: Mapped[UUID] = mapped_column(unique=True)
    handle: Mapped[UUID] = mapped_column(unique=True)
    recipient: Mapped[UUID]
    caller_root: Mapped[str] = mapped_column(sa.String(71))
    caller_location_digest: Mapped[str] = mapped_column(sa.String(64))
    home: Mapped[str] = mapped_column(sa.String(500))
    audience: Mapped[str] = mapped_column(sa.String(500))
    location_digest: Mapped[str] = mapped_column(sa.String(64))


class ProtectedRefreshCounter(Base):
    __tablename__ = "protected_refresh_counters"
    __table_args__ = (
        sa.CheckConstraint(
            "cardinality(timestamps) <= 132", name="ck_protected_refresh_counter_bound"
        ),
    )

    binding_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("protected_refresh_bindings.id", ondelete="CASCADE"), primary_key=True
    )
    timestamps: Mapped[list[datetime]] = mapped_column(ARRAY(sa.DateTime(timezone=True)))


class ProtectedRefreshSlot(Base):
    __tablename__ = "protected_refresh_slots"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    owner: Mapped[UUID | None]
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
