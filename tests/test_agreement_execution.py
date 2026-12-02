"""Agreement-required fences exercise the shared V3 engine on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID

import pytest
import test_agreement_lifecycle
from fastapi import HTTPException
from sqlalchemy import select
from test_agreement_lifecycle import accept, activate, revoke, successor
from test_agreements import bilateral, identity
from test_peer_grants import worker
from test_scoped_authority import ARTIFACT, SCOPES, issue, send_scoped
from test_typed_execution import request, submission

from agent_commons import agreement_execution, typed_tasks
from agent_commons.a2a_task_models import A2ATask
from agent_commons.a2a_tasks import RPCRequest
from agent_commons.agreement_models import AgreementHead
from agent_commons.authority import inline_authority
from agent_commons.client import _sign, public_multikey
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.peer_enrollment import approve_peer, revoke_approval
from agent_commons.peer_models import PeerApproval
from agent_commons.receipts import ReceiptPayload, ReceiptSignature
from agent_commons.rotation_models import AgentIdentityKeyState

SKILL = "analysis.summary@1"
setup_agreement = test_agreement_lifecycle.setup_agreement


@pytest.fixture
def bound(setup_agreement, monkeypatch):
    terms, caller, executor, inputs, _ = setup_agreement
    owner = inputs["owner"]
    for name, value in {
        "agreement_execution": True,
        "a2a_database_grants": True,
        "registration_admission": "invite",
        "a2a_native": True,
        "collaboration_execution": True,
        "scoped_authority_issuance": True,
        "execution_receipts": True,
        "preview_limits": True,
        "preview_task_rate_per_grant": 100,
        "preview_task_burst_per_grant": 32,
        "preview_tasks_per_second": 100,
        "collaboration_skills": {owner: (SKILL,)},
    }.items():
        monkeypatch.setattr(settings, name, value)
    accept(bilateral(terms, caller, executor), inputs)
    with SessionLocal.begin() as db:
        legacy_id = approve_peer(
            db,
            reference_id=inputs["reference_id"],
            expected_root=terms.caller_root,
            recipient=owner,
            scopes=SCOPES,
            authority=inline_authority(owner, SKILL),
        )
        approval_id = approve_peer(
            db,
            reference_id=inputs["reference_id"],
            expected_root=terms.caller_root,
            recipient=owner,
            scopes=SCOPES,
            authority=terms.authority(owner),
            require_agreement=True,
        )
        assert approval_id != legacy_id
    with worker() as http:
        grant = issue(http, approval_id, caller)
        legacy = issue(http, legacy_id, caller)
        yield terms, caller, executor, inputs, approval_id, http, grant, legacy


def submit(http, grant, *, native=False, **changes):
    body = submission(**({"authority_digest": grant.authority.digest()} | changes))
    response = send_scoped(http, grant, body, native=native)
    return body, response


def row(task_id):
    with SessionLocal() as db:
        return db.get(A2ATask, task_id)


@pytest.mark.parametrize("native", [False, True])
def test_bound_admission_exact_selection_and_historical_replay(bound, native):
    terms, caller, executor, inputs, approval, http, grant, legacy = bound
    assert submit(http, grant, native=native)[1].status_code == 403
    activate(terms, inputs)
    assert (
        submit(http, grant, native=native, authority_digest=legacy.authority.digest())[
            1
        ].status_code
        == 403
    )
    assert "error" in submit(http, grant, native=native, skill="report.markdown@1")[1].json()
    body, response = submit(http, grant, native=native)
    assert response.status_code == 200
    assert "error" not in response.json()
    claimed = typed_tasks.claim()
    assert claimed is not None
    assert claimed.execution_budget == terms.limits.max_execution_seconds
    assert row(claimed.id).grant_id == grant.grant_id
    assert typed_tasks.authorize_start(claimed)
    assert typed_tasks.finish(claimed, ARTIFACT)
    replacement = successor(terms)
    accept(bilateral(replacement, caller, executor), inputs)
    assert submit(http, grant, native=native)[1].status_code == 403
    replay = send_scoped(http, grant, body, native=native)
    assert replay.status_code == 200 and "error" not in replay.json()
    assert typed_tasks.claim() is None
    get = request("tasks/get", {"id": str(claimed.id)})
    assert "error" not in send_scoped(http, grant, get, native=native).json()
    assert "error" in send_scoped(http, legacy, get, native=native).json()
    assert submit(http, legacy, native=native)[1].status_code == 200
    with SessionLocal() as db:
        assert db.get(PeerApproval, approval).required_agreement_digest == terms.digest()


@pytest.mark.parametrize("failure", ["missing", "expired", "controller", "destination", "disabled"])
def test_bound_stale_context_fails_closed_and_legacy_remains(bound, monkeypatch, failure):
    terms, _, _, inputs, _, http, grant, legacy = bound
    activate(terms, inputs)
    with SessionLocal.begin() as db:
        if failure == "missing":
            db.delete(db.get(AgreementHead, (inputs["owner"], UUID(terms.agreement_id))))
        elif failure == "controller":
            local = db.get(AgentIdentityKeyState, inputs["owner"])
            local.sequence = 1
            local.current_public_key_multibase = public_multikey(identity(3)[0])
        elif failure == "destination":
            # The accepted endpoint proof is no longer the current binding.
            head = db.get(AgreementHead, (inputs["owner"], UUID(terms.agreement_id)))
            head.executor_location_digest = "f" * 64
    if failure == "expired":
        monkeypatch.setattr(
            agreement_execution, "_clock", lambda db: datetime.fromtimestamp(terms.valid_until, UTC)
        )
    if failure == "disabled":
        monkeypatch.setattr(settings, "agreement_execution", False)
    assert submit(http, grant)[1].status_code == 403
    assert submit(http, legacy)[1].status_code == 200


def change_limits(bound, **limits):
    terms, caller, executor, inputs, _, http, *_ = bound
    replacement = successor(terms, limits=terms.limits.model_copy(update=limits))
    accept(bilateral(replacement, caller, executor), inputs)
    with SessionLocal.begin() as db:
        identifier = approve_peer(
            db,
            reference_id=inputs["reference_id"],
            expected_root=terms.caller_root,
            recipient=inputs["owner"],
            scopes=SCOPES,
            authority=replacement.authority(inputs["owner"]),
            require_agreement=True,
        )
    grant = issue(http, identifier, caller)
    activate(replacement, inputs)
    return grant


def test_input_output_and_execution_budget(bound):
    terms, _, _, inputs, _, http, _, _ = bound
    activate(terms, inputs)
    limited = change_limits(bound, max_input_bytes=30, max_output_bytes=1, max_execution_seconds=1)
    rejected = submit(http, limited, input={"values": [10000] * 10})[1]
    assert rejected.json()["error"]["code"] == -32602
    assert submit(http, limited)[1].status_code == 200
    claimed = typed_tasks.claim()
    assert claimed.execution_budget == 1
    assert typed_tasks.finish(claimed, ARTIFACT)
    assert row(claimed.id).state == "failed"
    assert "artifacts" not in row(claimed.id).result
    assert submit(http, limited)[1].status_code == 200
    claimed = typed_tasks.claim()
    with SessionLocal.begin() as db:
        task = db.get(A2ATask, claimed.id)
        assert task.execution_expires_at < task.deadline
        task.execution_expires_at = typed_tasks._clock(db) - timedelta(seconds=1)
    assert not typed_tasks.authorize_start(claimed)
    assert row(claimed.id).state == "rejected"


@pytest.mark.parametrize("stage", ["admission", "claim", "launch", "receipt"])
def test_revocation_serializes_against_execution(bound, monkeypatch, stage):
    terms, _, executor, inputs, _, http, grant, _ = bound
    activate(terms, inputs)
    if stage == "admission":
        body = submission(authority_digest=grant.authority.digest())
        rpc = RPCRequest.model_validate(body)

        def attempt():
            try:
                typed_tasks.dispatch(grant.token.get_secret_value(), rpc)
            except HTTPException as exc:
                assert exc.status_code == 403
                return False
            return True
    else:
        before = submit(http, grant, **({"receipt": True} if stage == "receipt" else {}))[1]
        task_id = UUID(before.json()["result"]["id"])
        if stage == "claim":
            attempt = typed_tasks.claim
        else:
            claimed = typed_tasks.claim()
            if stage == "launch":

                def attempt():
                    return typed_tasks.authorize_start(claimed)
            else:
                assert typed_tasks.finish(claimed, ARTIFACT)
                payload = ReceiptPayload.model_validate(row(task_id).receipt_candidate["receipt"])
                signature = ReceiptSignature(
                    receipt_id=payload.receipt_id,
                    signature_multibase=_sign(executor, payload.signing_payload()),
                )

                def attempt():
                    with SessionLocal.begin() as db:
                        return typed_tasks.finalize_receipt(db, inputs["owner"], task_id, signature)

    entered = Event()
    original = typed_tasks.lock_agreement

    def reaching_lock(*args):
        entered.set()
        return original(*args)

    monkeypatch.setattr(typed_tasks, "lock_agreement", reaching_lock)
    with ThreadPoolExecutor(1) as pool:
        with SessionLocal.begin() as db:
            from agent_commons.agreement_lifecycle import revoke_agreement

            revoke_agreement(db, inputs["owner"], UUID(terms.agreement_id), terms.digest())
            result = pool.submit(attempt)
            assert entered.wait(timeout=1)
        assert not result.result(timeout=3)
    if stage != "admission":
        assert "artifacts" not in row(task_id).result
        assert row(task_id).state == "rejected"


def test_grant_revocation_and_agreement_revocation_can_race(bound):
    terms, _, _, inputs, approval, http, grant, _ = bound
    activate(terms, inputs)
    gate = Barrier(2)

    def stop_grant():
        gate.wait(timeout=2)
        with SessionLocal.begin() as db:
            revoke_approval(db, approval)

    def stop_agreement():
        gate.wait(timeout=2)
        revoke(terms, inputs)

    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(fn) for fn in (stop_grant, stop_agreement)]
        for task in tasks:
            task.result(timeout=5)
    assert submit(http, grant)[1].status_code == 401
    with SessionLocal() as db:
        assert db.scalar(select(AgreementHead.state)) == "revoked"


def test_previous_writer_cannot_insert_or_publish_protected_rows(bound):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from agent_commons.db import engine

    migration = import_module("migrations.versions.0026_agreement_execution")
    terms, _, _, inputs, _, http, grant, _ = bound
    activate(terms, inputs)
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.install_task_write_guard()
    try:
        before = submit(http, grant)[1]
        task_id = UUID(before.json()["result"]["id"])
        with (
            engine.begin() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            # An older web process writes the original column set.
            with pytest.raises(IntegrityError, match="Agreement-aware task writer"):
                with connection.begin_nested():
                    connection.execute(
                        text("""
                        INSERT INTO a2a_tasks
                            (id, caller_root, recipient_agent_id, message_id, request_digest,
                             result, expires_at, skill, state, task_input, deadline,
                             grant_id, authority_digest)
                        SELECT gen_random_uuid(), caller_root, recipient_agent_id,
                            'old-writer', request_digest, result, expires_at, skill, state,
                            task_input, deadline, grant_id, authority_digest
                        FROM a2a_tasks WHERE id = :id
                    """),
                        {"id": task_id},
                    )
            # Likewise, old workers cannot claim or finish existing protected rows.
            for state in ("working", "completed"):
                with pytest.raises(IntegrityError, match="Agreement-aware task writer"):
                    with connection.begin_nested():
                        connection.execute(
                            text("UPDATE a2a_tasks SET state = :state WHERE id = :id"),
                            {"id": task_id, "state": state},
                        )
            with pytest.raises(RuntimeError, match="Agreement execution records exist"):
                migration.downgrade()
        claimed = typed_tasks.claim()
        assert claimed.id == task_id and typed_tasks.finish(claimed, ARTIFACT)
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP TRIGGER agreement_task_writer ON a2a_tasks"))
            connection.execute(text("DROP FUNCTION fence_agreement_task_writes()"))


def test_completed_receipt_keeps_agreement_evidence_after_revocation(bound):
    terms, _, executor, inputs, _, http, grant, _ = bound
    activate(terms, inputs)
    _, response = submit(http, grant, receipt=True)
    task_id = UUID(response.json()["result"]["id"])
    claimed = typed_tasks.claim()
    assert typed_tasks.finish(claimed, ARTIFACT)
    payload = ReceiptPayload.model_validate(row(task_id).receipt_candidate["receipt"])
    assert payload.agreement_sha256 == terms.digest()
    signature = ReceiptSignature(
        receipt_id=payload.receipt_id,
        signature_multibase=_sign(executor, payload.signing_payload()),
    )
    with SessionLocal.begin() as db:
        assert typed_tasks.finalize_receipt(db, inputs["owner"], task_id, signature)
    revoke(terms, inputs)
    result = send_scoped(http, grant, request("tasks/get", {"id": str(task_id)})).json()["result"]
    receipt = result["metadata"]["agentCommonsExecutionReceipt"]
    assert receipt["receipt"]["agreement_sha256"] == terms.digest()
    assert result["status"]["state"] == "completed"


@pytest.mark.parametrize("field", ["input_schema_sha256", "resource", "purpose"])
def test_operator_rejects_nonmatching_signed_authority(bound, field):
    terms, _, _, inputs, _, _, grant, _ = bound
    wrong = grant.authority.model_copy(update={field: "unexpected"})
    with pytest.raises(ValueError, match="exact approval authority"):
        with SessionLocal.begin() as db:
            approve_peer(
                db,
                reference_id=inputs["reference_id"],
                expected_root=terms.caller_root,
                recipient=inputs["owner"],
                scopes=SCOPES,
                authority=wrong,
                require_agreement=True,
            )


def test_agreement_required_approval_rejects_wrong_agreement_digest(bound):
    terms, _, _, inputs, _, _, grant, _ = bound
    wrong = grant.authority.model_copy(update={"agreement_sha256": "0" * 64})
    with pytest.raises(ValueError, match="not the accepted head"):
        with SessionLocal.begin() as db:
            approve_peer(
                db,
                reference_id=inputs["reference_id"],
                expected_root=terms.caller_root,
                recipient=inputs["owner"],
                scopes=SCOPES,
                authority=wrong,
                require_agreement=True,
            )
    with SessionLocal() as db:
        assert db.scalars(
            select(PeerApproval.required_agreement_digest).where(
                PeerApproval.recipient_agent_id == inputs["owner"],
                PeerApproval.required_agreement_digest.is_not(None),
            )
        ).all() == [terms.digest()]
