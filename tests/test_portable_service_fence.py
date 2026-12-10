"""Test the RC1-A database fence without relying on a portable-aware worker."""

from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from threading import Barrier
from uuid import UUID

import pytest
import test_scoped_authority
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_scoped_authority import reserve, send_scoped
from test_typed_execution import submission

from agent_commons.db import SessionLocal, engine
from agent_commons.peer_enrollment import revoke_approval

# The scoped fixture needs the underlying peer registration fixture in this module.
enrollment = test_scoped_authority.enrollment
scoped = test_scoped_authority.scoped
migration = import_module("migrations.versions.0032_portable_service_fence")


def test_portable_fence_denies_legacy_sql_writes_and_rolls_back(scoped):
    _, grant, approval, *_ = scoped
    task_id = UUID(reserve(scoped)["id"])
    params = {"task": task_id, "approval": approval, "grant": grant.grant_id, "digest": "a" * 64}
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        for statement in (
            "UPDATE peer_approvals SET portable_service_sha256 = :digest WHERE id = :approval",
            "UPDATE peer_grants SET portable_service_sha256 = :digest WHERE id = :grant",
            "UPDATE a2a_tasks SET portable_service_sha256 = :digest WHERE id = :task",
            "UPDATE a2a_tasks SET skill = 'v3:portable:example@1' WHERE id = :task",
            """UPDATE a2a_tasks SET result =
                  '{"metadata":{"agentCommonsPortableServiceReceipt":{}}}'
               WHERE id = :task""",
            """UPDATE peer_grants SET authority =
                  authority || jsonb_build_object('service_sha256', CAST(:digest AS text))
               WHERE id = :grant""",
            """INSERT INTO a2a_tasks (
                   id, caller_root, recipient_agent_id, message_id, request_digest,
                   result, expires_at, skill, state
               ) SELECT gen_random_uuid(), caller_root, recipient_agent_id, 'portable-task',
                        request_digest, result, expires_at, 'portable:example@1', 'submitted'
                 FROM a2a_tasks WHERE id = :task""",
        ):
            with pytest.raises(IntegrityError) as error, connection.begin_nested():
                connection.execute(text(statement), params)
            assert error.value.orig.diag.constraint_name.startswith(
                (
                    "ck_task_portable",
                    "ck_peer_grants_portable",
                    "ck_approval_portable",
                    "ck_grant_portable",
                )
            )

        assert connection.execute(
            text("SELECT state, portable_service_sha256 FROM a2a_tasks WHERE id = :task"), params
        ).one() == ("submitted", None)

        migration.downgrade()
        assert (
            connection.execute(
                text("SELECT state FROM a2a_tasks WHERE id = :task"), params
            ).scalar_one()
            == "submitted"
        )


@pytest.mark.parametrize("native", [False, True])
def test_portable_service_cannot_use_a_builtin_grant(scoped, native):
    http, grant, *_ = scoped
    response = send_scoped(
        http,
        grant,
        submission(
            skill="example.double@1",
            input={"value": 3},
            authority_digest=grant.authority.digest(),
        ),
        native=native,
    )
    assert response.status_code in (200, 403)
    assert "error" in response.json() or response.status_code == 403
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM a2a_tasks")) == 0


def test_old_writer_cannot_publish_portable_result_during_revocation(scoped):
    _, grant, approval, *_ = scoped
    task_id = UUID(reserve(scoped)["id"])
    ready = Barrier(2)

    def revoke():
        with SessionLocal.begin() as session:
            ready.wait(timeout=5)
            revoke_approval(session, approval)

    def publish():
        with pytest.raises(IntegrityError) as refused, engine.begin() as connection:
            ready.wait(timeout=5)
            connection.execute(
                text(
                    """UPDATE a2a_tasks SET state = 'completed',
                          result = '{"metadata":{"agentCommonsPortableServiceReceipt":{}}}'
                       WHERE id = :task"""
                ),
                {"task": task_id},
            )
        assert refused.value.orig.diag.constraint_name == "ck_task_portable_legacy_path"

    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            revoke_work = pool.submit(revoke)
            publish_work = pool.submit(publish)
            revoke_work.result(timeout=10)
            publish_work.result(timeout=10)
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    text("SELECT state FROM a2a_tasks WHERE id = :task"), {"task": task_id}
                )
                == "submitted"
            )
            assert (
                connection.scalar(
                    text("SELECT revoked_at IS NOT NULL FROM peer_grants WHERE id = :grant"),
                    {"grant": grant.grant_id},
                )
                is True
            )
    finally:
        with (
            engine.begin() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            migration.downgrade()
