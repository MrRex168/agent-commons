"""Give each grant its own bounded receiver status quota."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0030_exact_status_counters"
down_revision = "0029_exact_refresh_counters"
branch_labels = None
depends_on = None


def _require_quiet(table: str, predicate: str) -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM {table} AS counters
                CROSS JOIN LATERAL unnest(counters.timestamps) AS stamp(value)
                WHERE {predicate} AND stamp.value > clock_timestamp() - interval '1 second'
            ) THEN
                RAISE EXCEPTION 'Drain grant-status workers and wait one second before migrating';
            END IF;
        END $$;
    """)


def upgrade() -> None:
    op.execute("LOCK TABLE preview_quotas IN ACCESS EXCLUSIVE MODE")
    _require_quiet("preview_quotas", "counters.bucket LIKE 'grant-status-grant:%'")
    op.execute("DELETE FROM preview_quotas WHERE bucket LIKE 'grant-status-grant:%'")
    op.create_check_constraint(
        "ck_preview_quotas_no_legacy_status",
        "preview_quotas",
        "bucket NOT LIKE 'grant-status-grant:%'",
    )
    op.create_table(
        "grant_status_counters",
        sa.Column(
            "grant_id",
            sa.Uuid(),
            sa.ForeignKey("peer_grants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("timestamps", ARRAY(sa.DateTime(timezone=True)), nullable=False),
        sa.CheckConstraint("cardinality(timestamps) <= 4", name="ck_grant_status_counter_bound"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE grant_status_counters IN ACCESS EXCLUSIVE MODE")
    _require_quiet("grant_status_counters", "TRUE")
    op.drop_table("grant_status_counters")
    op.drop_constraint("ck_preview_quotas_no_legacy_status", "preview_quotas", type_="check")
