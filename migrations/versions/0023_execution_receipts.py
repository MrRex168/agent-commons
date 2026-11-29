"""Store private receipt candidates on their original task rows."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0023_execution_receipts"
down_revision = "0022_scoped_authority"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("a2a_tasks", sa.Column("receipt_candidate", JSONB(none_as_null=True)))


def downgrade():
    connection = op.get_bind()
    connection.execute(sa.text("LOCK TABLE a2a_tasks IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM a2a_tasks WHERE receipt_candidate IS NOT NULL "
            "OR state IN ('receipt-queued', 'receipt-work', 'receipt-signing'))"
        )
    ):
        raise RuntimeError("Drain receipt-enabled tasks before downgrade")
    op.drop_column("a2a_tasks", "receipt_candidate")
