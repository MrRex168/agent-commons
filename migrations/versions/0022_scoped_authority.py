"""Add exact execution authority to peer grants and typed reservations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0022_scoped_authority"
down_revision = "0021_a2a_task_pagination"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("peer_approvals", "peer_grants"):
        op.add_column(table, sa.Column("authority", JSONB(none_as_null=True)))
        op.create_check_constraint(
            f"ck_{table}_authority",
            table,
            "authority IS NULL OR (skill_scopes IS NULL AND jsonb_typeof(authority) = 'object' "
            "AND octet_length(authority::text) <= 1024)",
        )
    op.add_column("a2a_tasks", sa.Column("authority_digest", sa.String(64)))
    op.create_check_constraint(
        "ck_a2a_tasks_authority",
        "a2a_tasks",
        "(authority_digest IS NULL AND (skill IS NULL OR skill NOT LIKE 'v3:%')) OR "
        "(authority_digest IS NOT NULL AND authority_digest ~ '^[0-9a-f]{64}$' "
        "AND skill IS NOT NULL AND skill LIKE 'v3:%' AND grant_id IS NOT NULL)",
    )


def downgrade():
    connection = op.get_bind()
    connection.execute(
        sa.text("LOCK TABLE a2a_tasks, peer_approvals, peer_grants IN ACCESS EXCLUSIVE MODE")
    )
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM a2a_tasks WHERE authority_digest IS NOT NULL) OR "
            "EXISTS (SELECT FROM peer_approvals WHERE authority IS NOT NULL) OR "
            "EXISTS (SELECT FROM peer_grants WHERE authority IS NOT NULL)"
        )
    ):
        raise RuntimeError("Scoped authority records must be archived and removed before downgrade")
    op.drop_constraint("ck_a2a_tasks_authority", "a2a_tasks", type_="check")
    op.drop_column("a2a_tasks", "authority_digest")
    for table in ("peer_grants", "peer_approvals"):
        op.drop_constraint(f"ck_{table}_authority", table, type_="check")
        op.drop_column(table, "authority")
