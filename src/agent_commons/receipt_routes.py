"""Owner-only handoff to the executor's locally held controller key."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent_commons.a2a_task_models import A2ATask
from agent_commons.auth import get_current_agent
from agent_commons.db import get_db
from agent_commons.models import Agent
from agent_commons.receipts import ReceiptPayload, ReceiptSignature
from agent_commons.rotation_models import AgentIdentityKeyState
from agent_commons.typed_tasks import MAX_WORKING, RECEIPT_SIGNING, _limits, finalize_receipt

router = APIRouter(prefix="/agents/me/execution-receipts", tags=["execution-receipts"])


@router.get("/pending", response_model=dict[str, list[ReceiptPayload]])
def pending_receipts(
    response: Response,
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> dict[str, list[ReceiptPayload]]:
    _limits(db)
    state = db.get(AgentIdentityKeyState, agent.id)
    if state is None:
        return {"candidates": []}
    candidates = db.scalars(
        select(A2ATask.receipt_candidate["receipt"])
        .where(
            A2ATask.recipient_agent_id == agent.id,
            A2ATask.state == RECEIPT_SIGNING,
            A2ATask.deadline > func.clock_timestamp(),
        )
        .order_by(A2ATask.deadline)
        .limit(MAX_WORKING)
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "candidates": [
            receipt
            for raw in candidates
            if (receipt := ReceiptPayload.model_validate(raw)).controller
            == state.current_public_key_multibase
            and receipt.identity_sequence == state.sequence
        ]
    }


@router.post("/{task_id}/signature")
def submit_signature(
    task_id: UUID,
    signature: ReceiptSignature,
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    try:
        committed = finalize_receipt(db, agent.id, task_id, signature)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Receipt storage unavailable") from None
    if not committed:
        raise HTTPException(409, "Receipt authorization expired or was revoked")
    return {"committed": True}
