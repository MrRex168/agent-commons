"""Add private evidence and policy records for local trust evaluation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0024_local_trust"
down_revision = "0023_execution_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "local_trust_evidence",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id", sa.Uuid(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("subject", sa.String(71), nullable=False),
        sa.Column("skill", sa.String(80), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("summary", JSONB(), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retained_until", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "digest"),
    )
    op.create_index(
        "ix_local_evidence_subject", "local_trust_evidence", ["owner_id", "subject", "skill"]
    )
    op.create_index("ix_local_evidence_retention", "local_trust_evidence", ["retained_until"])
    op.create_table(
        "local_trust_policies",
        sa.Column(
            "owner_id", sa.Uuid(), sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("subject", sa.String(71), primary_key=True),
        sa.Column("skill", sa.String(80), primary_key=True),
        sa.Column("policy", JSONB(), nullable=False),
    )


def downgrade():
    connection = op.get_bind()
    connection.execute(
        sa.text("LOCK TABLE local_trust_evidence, local_trust_policies IN ACCESS EXCLUSIVE MODE")
    )
    if connection.scalar(
        sa.text(
            "SELECT EXISTS(SELECT FROM local_trust_evidence) "
            "OR EXISTS(SELECT FROM local_trust_policies)"
        )
    ):
        raise RuntimeError("Remove local trust records explicitly before downgrade")
    op.drop_table("local_trust_policies")
    op.drop_table("local_trust_evidence")
