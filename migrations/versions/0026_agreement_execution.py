"""Add explicit agreement-bound approvals and mixed-version task write fencing."""

import sqlalchemy as sa
from alembic import op

revision = "0026_agreement_execution"
down_revision = "0025_agreement_lifecycle"
branch_labels = None
depends_on = None

PAIR_KEY = "peer_approvals_caller_root_recipient_agent_id_key"


def upgrade():
    op.add_column("peer_approvals", sa.Column("required_agreement_digest", sa.String(64)))
    op.create_check_constraint(
        "ck_peer_required_agreement",
        "peer_approvals",
        "required_agreement_digest IS NULL OR ("
        "required_agreement_digest ~ '^[0-9a-f]{64}$' AND "
        "required_agreement_digest IS NOT DISTINCT FROM authority->>'agreement_sha256')",
    )
    op.create_index(
        "uq_peer_approval_legacy",
        "peer_approvals",
        ["caller_root", "recipient_agent_id"],
        unique=True,
        postgresql_where=sa.text("required_agreement_digest IS NULL"),
    )
    op.create_index(
        "uq_peer_approval_agreement_digest",
        "peer_approvals",
        ["caller_root", "recipient_agent_id", sa.text("(authority->>'agreement_sha256')")],
        unique=True,
        postgresql_where=sa.text("authority->>'agreement_sha256' IS NOT NULL"),
    )
    op.drop_constraint(PAIR_KEY, "peer_approvals", type_="unique")
    op.add_column("a2a_tasks", sa.Column("required_agreement_digest", sa.String(64)))
    op.add_column("a2a_tasks", sa.Column("execution_expires_at", sa.DateTime(timezone=True)))
    install_task_write_guard()


def install_task_write_guard():
    op.execute("""
        CREATE OR REPLACE FUNCTION fence_agreement_task_writes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE binding text;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.required_agreement_digest IS DISTINCT FROM OLD.required_agreement_digest OR (
                    OLD.required_agreement_digest IS NOT NULL AND (
                    NEW.grant_id IS DISTINCT FROM OLD.grant_id OR
                    current_setting('agent_commons.agreement_writer', true) IS DISTINCT FROM 'v1'
                )) THEN
                    RAISE EXCEPTION 'Agreement-aware task writer required' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            SELECT a.required_agreement_digest INTO binding
            FROM peer_grants g JOIN peer_approvals a ON a.id = g.approval_id
            WHERE g.id = NEW.grant_id;
            IF binding IS DISTINCT FROM NEW.required_agreement_digest OR (
                binding IS NOT NULL AND
                current_setting('agent_commons.agreement_writer', true) IS DISTINCT FROM 'v1'
            ) THEN
                RAISE EXCEPTION 'Agreement-aware task writer required' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER agreement_task_writer
        BEFORE INSERT OR UPDATE ON a2a_tasks
        FOR EACH ROW EXECUTE FUNCTION fence_agreement_task_writes()
    """)


def downgrade():
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE a2a_tasks, peer_approvals IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM peer_approvals WHERE required_agreement_digest IS NOT NULL)
            OR EXISTS (SELECT 1 FROM a2a_tasks WHERE required_agreement_digest IS NOT NULL)
    """)
    ):
        raise RuntimeError(
            "Agreement execution records exist; retain the schema or restore a backup"
        )
    op.execute("DROP TRIGGER agreement_task_writer ON a2a_tasks")
    op.execute("DROP FUNCTION fence_agreement_task_writes()")
    op.drop_column("a2a_tasks", "execution_expires_at")
    op.drop_column("a2a_tasks", "required_agreement_digest")
    op.create_unique_constraint(PAIR_KEY, "peer_approvals", ["caller_root", "recipient_agent_id"])
    op.drop_index("uq_peer_approval_agreement_digest", table_name="peer_approvals")
    op.drop_index("uq_peer_approval_legacy", table_name="peer_approvals")
    op.drop_constraint("ck_peer_required_agreement", "peer_approvals", type_="check")
    op.drop_column("peer_approvals", "required_agreement_digest")
