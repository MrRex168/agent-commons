"""Store receiver-issued proof-of-possession status credentials."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_grant_status"
down_revision = "0026_agreement_execution"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "grant_status_credentials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "grant_id",
            sa.Uuid(),
            sa.ForeignKey("peer_grants.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("home", sa.String(500), nullable=False),
        sa.Column("home_key", sa.String(128), nullable=False),
        sa.Column("caller_location", sa.String(64), nullable=False),
        sa.Column("recipient_location", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invalidated", sa.Boolean(), nullable=False),
        sa.Column("nonces", JSONB(), nullable=False),
    )


def downgrade():
    op.drop_table("grant_status_credentials")
