"""Tie protected refresh counters to exact enrollments."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0029_exact_refresh_counters"
down_revision = "0028_protected_refresh"
branch_labels = None
depends_on = None


def _require_quiet(table: str, predicate: str):
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM {table} AS counters
                CROSS JOIN LATERAL unnest(counters.timestamps) AS stamp(value)
                WHERE {predicate} AND stamp.value > clock_timestamp() - interval '60 seconds'
            ) THEN
                RAISE EXCEPTION 'Drain protected refresh and wait 60 seconds before migrating';
            END IF;
        END $$;
    """)


def upgrade():
    _require_quiet("preview_quotas", "counters.bucket LIKE 'protected:binding:%'")
    op.create_table(
        "protected_refresh_counters",
        sa.Column(
            "binding_id",
            sa.Uuid(),
            sa.ForeignKey("protected_refresh_bindings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("timestamps", ARRAY(sa.DateTime(timezone=True)), nullable=False),
        sa.CheckConstraint(
            "cardinality(timestamps) <= 132", name="ck_protected_refresh_counter_bound"
        ),
    )
    op.execute("DELETE FROM preview_quotas WHERE bucket LIKE 'protected:binding:%'")


def downgrade():
    _require_quiet("protected_refresh_counters", "TRUE")
    op.drop_table("protected_refresh_counters")
