"""Reserve portable service bindings and deny execution until an executor ships."""

import sqlalchemy as sa
from alembic import op

revision = "0032_portable_service_fence"
down_revision = "0031_usage_accounting"
branch_labels = None
depends_on = None

BINDINGS = {
    "agreement_revisions": "ck_agreement_portable_disabled",
    "peer_approvals": "ck_approval_portable_disabled",
    "peer_grants": "ck_grant_portable_disabled",
    "a2a_tasks": "ck_task_portable_disabled",
}
TASK_FENCE = (
    "(skill IS NULL OR (skill NOT LIKE 'portable:%' AND skill NOT LIKE 'v3:portable:%')) "
    "AND result #> '{metadata,agentCommonsPortableServiceReceipt}' IS NULL"
)


def upgrade() -> None:
    for table, constraint in BINDINGS.items():
        op.add_column(table, sa.Column("portable_service_sha256", sa.String(64)))
        op.create_check_constraint(constraint, table, "portable_service_sha256 IS NULL")
    op.create_check_constraint("ck_task_portable_legacy_path", "a2a_tasks", TASK_FENCE)
    for table in ("peer_approvals", "peer_grants"):
        op.create_check_constraint(
            f"ck_{table}_portable_legacy_path", table, "authority->'service_sha256' IS NULL"
        )


def downgrade() -> None:
    for table in ("peer_grants", "peer_approvals"):
        op.drop_constraint(f"ck_{table}_portable_legacy_path", table, type_="check")
    op.drop_constraint("ck_task_portable_legacy_path", "a2a_tasks", type_="check")
    for table, constraint in reversed(BINDINGS.items()):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "portable_service_sha256")
