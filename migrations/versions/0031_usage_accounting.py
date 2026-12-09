"""Store one optional receipt-backed usage unit per committed agreement task."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0031_usage_accounting"
down_revision = "0030_exact_status_counters"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "a2a_tasks",
        sa.Column("account_usage", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "usage_records",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id", sa.Uuid(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("caller_root", sa.String(71), nullable=False),
        sa.Column("message_id", sa.String(128), nullable=False),
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("receipt_sha256", sa.String(64), nullable=False),
        sa.Column("agreement_sha256", sa.String(64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signed_receipt", JSONB(), nullable=False),
        sa.UniqueConstraint("receipt_id", name="uq_usage_receipt"),
        sa.UniqueConstraint("owner_id", "caller_root", "message_id", name="uq_usage_owner_message"),
        sa.CheckConstraint(
            "octet_length(signed_receipt::text) <= 8192", name="ck_usage_receipt_size"
        ),
    )
    op.create_index("ix_usage_owner_task", "usage_records", ["owner_id", "task_id"])
    op.create_index("ix_usage_records_expires_at", "usage_records", ["expires_at"])
    # Older writers can read the additive schema but must not publish an
    # accounted result without an accounting row in the same transaction.
    op.execute("""
        CREATE FUNCTION require_task_usage() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM usage_records
                WHERE task_id = NEW.id AND owner_id = NEW.recipient_agent_id
                    AND caller_root = NEW.caller_root AND message_id = NEW.message_id
                    AND agreement_sha256 = NEW.required_agreement_digest
                    AND receipt_id::text =
                        NEW.result #>> '{metadata,agentCommonsExecutionReceipt,receipt,receipt_id}'
            ) THEN
                RAISE EXCEPTION 'Accounted task completion requires its usage record'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END
        $$;
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER require_task_usage
        AFTER INSERT OR UPDATE ON a2a_tasks
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.account_usage AND NEW.state = 'completed')
        EXECUTE FUNCTION require_task_usage();
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE a2a_tasks, usage_records IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM usage_records WHERE expires_at > clock_timestamp())
                OR EXISTS (
                    SELECT 1 FROM a2a_tasks WHERE account_usage
                        AND state NOT IN ('completed', 'failed', 'canceled', 'rejected')
                )
            THEN
                RAISE EXCEPTION 'Drain accounted tasks and preserve usage before downgrading';
            END IF;
        END
        $$;
    """)
    op.execute("DROP TRIGGER require_task_usage ON a2a_tasks")
    op.execute("DROP FUNCTION require_task_usage()")
    op.drop_table("usage_records")
    op.drop_column("a2a_tasks", "account_usage")
