"""Atomic optional receiver usage accounting over both A2A bindings."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
import test_agreement_execution
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from test_agreement_execution import row, submit
from test_agreement_lifecycle import activate, revoke
from test_scoped_authority import ARTIFACT, send_scoped

from agent_commons import typed_tasks, usage_accounting
from agent_commons.a2a_tasks import RPCError, SendParams, _send_task
from agent_commons.client import _sign
from agent_commons.config import A2ATaskPeer, settings
from agent_commons.db import SessionLocal
from agent_commons.receipt_routes import router as receipt_router
from agent_commons.receipts import ReceiptContext, ReceiptPayload, ReceiptSignature
from agent_commons.usage_accounting import UsageRecord
from agent_commons.usage_evidence import UsageEvidence

bound = test_agreement_execution.bound
setup_agreement = test_agreement_execution.setup_agreement

OWNER = {"Authorization": "Bearer executor-api"}
OTHER = {"Authorization": "Bearer other-api"}
USAGE = "/agents/me/usage"


@pytest.fixture
def accounting(bound, monkeypatch):
    monkeypatch.setattr(settings, "usage_accounting", True)
    activate(bound[0], bound[3])
    app = FastAPI()
    app.include_router(usage_accounting.router)
    app.include_router(receipt_router)
    with TestClient(app) as client:
        yield bound, client


def stage(bound, **kwargs):
    _, _, executor, _, _, http, grant, _ = bound
    body, response = submit(http, grant, receipt=True, **kwargs)
    assert response.status_code == 200 and "error" not in response.json()
    task = typed_tasks.claim()
    assert typed_tasks.finish(task, ARTIFACT)
    payload = ReceiptPayload.model_validate(row(task.id).receipt_candidate["receipt"])
    signature = ReceiptSignature(
        receipt_id=payload.receipt_id,
        signature_multibase=_sign(executor, payload.signing_payload()),
    )
    return body, task.id, signature.model_dump(mode="json")


def publish(client, task_id, signature):
    return client.post(
        f"/agents/me/execution-receipts/{task_id}/signature", headers=OWNER, json=signature
    )


def test_cross_binding_replay_and_concurrent_publication(accounting):
    bound, client = accounting
    terms, _, _, inputs, _, http, grant, _ = bound
    body, task_id, signature = stage(bound)
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        return publish(client, task_id, signature).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: run(), range(2))) == [200, 404]
    assert row(task_id).state == "completed"
    for native in (False, True):
        replay = send_scoped(http, grant, body, native=native).json()
        result = replay["result"]
        assert (result["task"] if native else result)["id"] == str(task_id)

    page = client.get(USAGE, headers=OWNER)
    assert page.headers["cache-control"] == "no-store"
    (record,) = page.json()["items"]
    assert record["task_id"] == str(task_id) and record["units"] == 1
    assert record["agreement_sha256"] == terms.digest()
    path = f"{USAGE}/{task_id}/evidence"
    evidence = UsageEvidence.model_validate(client.get(path, headers=OWNER).json())
    # The fixture's independently resolved executor Card carries the controller lineage.
    context = ReceiptContext(
        task_id=task_id,
        message_id=body["params"]["message"]["messageId"],
        caller_root=terms.caller_root,
        executor_root=terms.executor_root,
        audience=terms.audience,
        grant_id=grant.grant_id,
        authority=grant.authority,
        input={"values": [2, 3, -1]},
        output=ARTIFACT,
    )
    lineage = inputs["cards"][1].lineage
    evidence.verify(lineage, context)
    with pytest.raises(ValueError, match="Invalid usage evidence"):
        evidence.model_copy(update={"receipt_sha256": "0" * 64}).verify(lineage, context)
    assert client.get(path).status_code == 401
    assert client.get(path, headers=OTHER).status_code == 404
    assert client.get(USAGE, headers=OTHER).json()["items"] == []
    assert client.get(path, headers={"Authorization": f"Bearer {grant.token}"}).status_code == 401

    _, pending, late_signature = stage(bound, native=True)
    revoke(terms, inputs)
    assert publish(client, pending, late_signature).status_code == 409
    assert client.get(path, headers=OWNER).json() == evidence.model_dump(mode="json")
    assert client.get(USAGE, headers=OWNER).json()["items"] == [record]


def test_accounting_database_failure_rolls_back_and_can_retry(accounting, monkeypatch):
    bound, client = accounting
    _, task_id, signature = stage(bound)

    def fail(db, *_):
        db.execute(text("SELECT 1 / 0"))

    with monkeypatch.context() as patch:
        patch.setattr(typed_tasks, "append_usage", fail)
        assert publish(client, task_id, signature).status_code == 503
    task = row(task_id)
    assert task.state == typed_tasks.RECEIPT_SIGNING
    assert "metadata" not in task.result
    assert client.get(USAGE, headers=OWNER).json()["items"] == []
    assert publish(client, task_id, signature).status_code == 200


@pytest.mark.parametrize("cap", ["MAX_PER_OWNER", "MAX_PER_RECEIVER"])
def test_retention_caps_and_old_message_protection(accounting, monkeypatch, cap):
    bound, client = accounting
    terms, _, _, _, _, http, grant, _ = bound
    body, first, signature = stage(bound)
    assert publish(client, first, signature).status_code == 200
    with SessionLocal.begin() as db:
        db.delete(db.get(typed_tasks.A2ATask, first))
    for native in (False, True):
        response = send_scoped(http, grant, body, native=native).json()
        assert response["error"]["code"] == -32010

    monkeypatch.setattr(usage_accounting, cap, 1)
    _, second, signature = stage(bound)
    assert publish(client, second, signature).status_code == 503
    assert row(second).state == typed_tasks.RECEIPT_SIGNING
    with SessionLocal.begin() as db:
        db.get(UsageRecord, first).expires_at = db.scalar(select(func.clock_timestamp()))
    assert client.get(f"{USAGE}/{first}/evidence", headers=OWNER).status_code == 404
    assert publish(client, second, signature).status_code == 200
    with SessionLocal() as db:
        (saved,) = db.scalars(select(UsageRecord)).all()
        assert saved.task_id == second and saved.agreement_sha256 == terms.digest()


def test_retained_message_blocks_unsigned_replay_without_blocking_fresh_work(
    accounting, monkeypatch
):
    bound, client = accounting
    terms, _, _, inputs, _, http, grant, legacy = bound
    body, first, signature = stage(bound)
    assert publish(client, first, signature).status_code == 200
    with SessionLocal.begin() as db:
        db.delete(db.get(typed_tasks.A2ATask, first))
    monkeypatch.setattr(settings, "usage_accounting", False)

    unsigned = deepcopy(body)
    message = unsigned["params"]["message"]
    message_id = message["messageId"]
    fields = message["parts"][0]["data"]
    fields.pop("receipt")
    fields["deadline"] = (datetime.now(UTC) + timedelta(seconds=15)).isoformat()
    for native in (False, True):
        assert send_scoped(http, grant, unsigned, native=native).json()["error"]["code"] == -32010
    fields["authority_digest"] = legacy.authority.digest()
    for native in (False, True):
        assert send_scoped(http, legacy, unsigned, native=native).json()["error"]["code"] == -32010

    # The text path uses the same caller/recipient/message namespace.
    peer = A2ATaskPeer(
        token_sha256="0" * 64,
        caller_root=terms.caller_root,
        recipient_agent_id=inputs["owner"],
        scopes={"message/send"},
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    text_params = SendParams.model_validate(
        {
            "message": {
                "kind": "message",
                "role": "user",
                "messageId": message_id,
                "parts": [{"kind": "text", "text": "synthetic content"}],
            }
        }
    )
    with pytest.raises(RPCError) as denied:
        _send_task(peer, text_params)
    assert denied.value.code == -32010
    assert typed_tasks.claim() is None
    different_caller = peer.model_copy(update={"caller_root": "sha256:" + "1" * 64})
    assert _send_task(different_caller, text_params)["status"]["state"] == "completed"

    assert "error" not in submit(http, legacy, native=True)[1].json()
    fresh = typed_tasks.claim()
    assert typed_tasks.finish(fresh, ARTIFACT)
    assert row(fresh.id).state == "completed"
    assert [item["task_id"] for item in client.get(USAGE, headers=OWNER).json()["items"]] == [
        str(first)
    ]
    with SessionLocal.begin() as db:
        db.get(UsageRecord, first).expires_at = db.scalar(select(func.clock_timestamp()))
    assert _send_task(peer, text_params)["status"]["state"] == "completed"


def test_optional_accounting_does_not_change_ordinary_work(accounting, monkeypatch):
    bound, client = accounting
    _, _, _, _, _, http, grant, _ = bound
    _, response = submit(http, grant)
    assert "error" not in response.json()
    claimed = typed_tasks.claim()
    assert typed_tasks.finish(claimed, ARTIFACT)
    assert row(claimed.id).state == "completed"

    monkeypatch.setattr(settings, "usage_accounting", False)
    _, task_id, signature = stage(bound)
    assert publish(client, task_id, signature).status_code == 200
    assert client.get(USAGE, headers=OWNER).json()["items"] == []


def test_pending_accounted_task_keeps_opt_in_across_setting_change(accounting, monkeypatch):
    bound, client = accounting
    _, task_id, signature = stage(bound)
    monkeypatch.setattr(settings, "usage_accounting", False)
    assert publish(client, task_id, signature).status_code == 200
    assert [item["task_id"] for item in client.get(USAGE, headers=OWNER).json()["items"]] == [
        str(task_id)
    ]
