"""Store operator-approved home status bindings and outbound slot leases."""

import sqlalchemy as sa
from alembic import op

revision = "0028_protected_refresh"
down_revision = "0027_grant_status"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "protected_refresh_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "caller_id", sa.Uuid(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "reference_id",
            sa.Uuid(),
            sa.ForeignKey("remote_agent_references.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("grant_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column("handle", sa.Uuid(), unique=True, nullable=False),
        sa.Column("recipient", sa.Uuid(), nullable=False),
        sa.Column("caller_root", sa.String(71), nullable=False),
        sa.Column("caller_location_digest", sa.String(64), nullable=False),
        sa.Column("home", sa.String(500), nullable=False),
        sa.Column("audience", sa.String(500), nullable=False),
        sa.Column("location_digest", sa.String(64), nullable=False),
    )
    slots = op.create_table(
        "protected_refresh_slots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("owner", sa.Uuid()),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(slots, [{"id": i} for i in range(8)])


def downgrade():
    op.drop_table("protected_refresh_slots")
    op.drop_table("protected_refresh_bindings")
