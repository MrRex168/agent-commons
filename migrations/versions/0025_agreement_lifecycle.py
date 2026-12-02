"""Add receiver-local private agreement heads and immutable revisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0025_agreement_lifecycle"
down_revision = "0024_local_trust"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agreement_revisions",
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("agents.id"), primary_key=True),
        sa.Column("agreement_id", sa.Uuid(), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column("service", JSONB()),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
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
    op.create_table(
        "agreement_heads",
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("agents.id"), primary_key=True),
        sa.Column("agreement_id", sa.Uuid(), primary_key=True),
        sa.Column("revision", sa.Integer()),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("caller_reference_id", sa.Uuid()),
        sa.Column("caller_location_digest", sa.String(64)),
        sa.Column("executor_card_url", sa.String(500)),
        sa.Column("executor_location_digest", sa.String(64)),
        sa.Column("rebind_required", sa.Boolean(), nullable=False),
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
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_agreement_revision_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Agreement revisions are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER agreement_revision_immutable
        BEFORE UPDATE OR DELETE ON agreement_revisions
        FOR EACH ROW EXECUTE FUNCTION reject_agreement_revision_change()
    """)


def downgrade():
    connection = op.get_bind()
    connection.execute(
        sa.text("LOCK TABLE agreement_heads, agreement_revisions IN ACCESS EXCLUSIVE MODE")
    )
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM agreement_revisions)")):
        raise RuntimeError("Private agreement history exists; restore a pre-upgrade backup instead")
    op.drop_table("agreement_heads")
    op.drop_table("agreement_revisions")
    op.execute("DROP FUNCTION reject_agreement_revision_change()")
