"""Transactional task storage for opt-in typed A2A execution."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import delete, func, select, text, tuple_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent_commons.a2a_task_models import A2ATask
from agent_commons.a2a_tasks import (
    MAX_RETAINED_TASKS,
    TASK_RETENTION,
    GetParams,
    RPCError,
    RPCRequest,
    SendConfiguration,
    StrictModel,
)
from agent_commons.agreement_execution import AgreementFence, current_fence, lock_agreement
from agent_commons.authority import SCOPED_SKILL_PREFIX, SCOPED_TOKEN_PREFIX
from agent_commons.collaboration import (
    BUILTIN_EXECUTABLE_SKILLS,
    _canonical,
    validate_typed_output,
    validate_typed_request,
)
from agent_commons.config import settings
from agent_commons.db import SessionLocal
from agent_commons.identity_crypto import verify_identity_signature
from agent_commons.peer_enrollment import scoped_policy
from agent_commons.peer_models import PeerApproval, PeerGrant
from agent_commons.preview_limits import consume, consume_grant
from agent_commons.receipts import (
    ReceiptPayload,
    ReceiptSignature,
    SignedExecutionReceipt,
    receipt_data_digest,
)
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.rotation_models import AgentIdentityKeyState
from agent_commons.usage_accounting import append_usage, message_accounted, reserve_usage

MAX_ACTIVE = 32
MAX_WORKING = 4
CLAIM_LOCK = 0x414332
RECEIPT_QUEUE = "receipt-queued"
RECEIPT_WORK = "receipt-work"
RECEIPT_SIGNING = "receipt-signing"
ACTIVE = ("submitted", "working", RECEIPT_QUEUE, RECEIPT_WORK, RECEIPT_SIGNING)
WORKING = ("working", RECEIPT_WORK)
TOKEN_PATTERN = re.compile(r"(?:a2c_|a2s_)[A-Za-z0-9_-]{43}")


class DataPart(StrictModel):
    kind: Literal["data"]
    data: dict


class TypedMessage(StrictModel):
    kind: Literal["message"]
    role: Literal["user"]
    messageId: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    parts: list[DataPart] = Field(min_length=1, max_length=1)


class TypedSend(StrictModel):
    message: TypedMessage
    configuration: SendConfiguration | None = None


def _limits(db: Session) -> None:
    db.execute(text("SET LOCAL statement_timeout = '2s'"))
    db.execute(text("SET LOCAL lock_timeout = '1s'"))
    db.execute(text("SET LOCAL agent_commons.agreement_writer = 'v1'"))


def _clock(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp()))


def _grant(
    db: Session, condition, *, enforce_agreement: bool = False
) -> tuple[PeerGrant, PeerApproval, AgreementFence | None] | None:
    # Discover the immutable grant association without a row lock, then lock
    # agreement head before approval, reference, grant, local identity and task.
    binding = db.execute(
        select(
            PeerApproval.id, PeerApproval.recipient_agent_id, PeerApproval.required_agreement_digest
        )
        .join(PeerGrant, PeerGrant.approval_id == PeerApproval.id)
        .where(condition, PeerApproval.audience == settings.api_url)
    ).one_or_none()
    if binding is None:
        return None
    digest = binding.required_agreement_digest
    head = (
        lock_agreement(db, binding.recipient_agent_id, digest)
        if enforce_agreement and settings.agreement_execution and digest is not None
        else None
    )
    approval = db.get(PeerApproval, binding.id, with_for_update=True, populate_existing=True)
    if approval is not None and (
        approval.audience != settings.api_url
        or approval.recipient_agent_id != binding.recipient_agent_id
        or approval.required_agreement_digest != digest
    ):
        return None
    if approval is None or not (approval.skill_scopes or approval.authority is not None):
        return None
    reference = None
    if approval.authority is not None:
        try:
            scoped_policy(approval)
        except ValueError:
            return None
        reference = db.get(RemoteAgentReference, approval.reference_id, with_for_update=True)
        if (
            reference is None
            or reference.root_fingerprint != approval.caller_root
            or reference.current_controller_public_key != approval.controller
            or reference.identity_sequence != approval.identity_sequence
            or reference.lineage is None
        ):
            return None
    grant = db.scalar(
        select(PeerGrant).where(condition, PeerGrant.approval_id == approval.id).with_for_update()
    )
    now = _clock(db)
    if (
        grant is None
        or grant.revoked_at is not None
        or grant.expires_at <= now
        or grant.skill_scopes != approval.skill_scopes
        or grant.authority != approval.authority
        or (reference is not None and reference.endpoint_status(now) != "authorized")
    ):
        return None
    fence = current_fence(db, head, approval, reference) if head is not None else None
    return grant, approval, fence


def _bearer_condition(token: str):
    scoped = token.startswith(SCOPED_TOKEN_PREFIX)
    return (PeerGrant.token_digest == hashlib.sha256(token.encode()).hexdigest()) & (
        PeerGrant.authority.is_not(None) if scoped else PeerGrant.authority.is_(None)
    )


def _enabled(approval: PeerApproval, key: str) -> bool:
    if approval.authority is not None:
        return key == scoped_policy(approval).skill
    return (
        key in BUILTIN_EXECUTABLE_SKILLS
        and key in (approval.skill_scopes or ())
        and key in settings.collaboration_skills.get(approval.recipient_agent_id, ())
    )


def _skill(task: A2ATask) -> str:
    return task.skill.removeprefix(SCOPED_SKILL_PREFIX) if task.authority_digest else task.skill


def _task_result(task: A2ATask, state: str, artifact: dict | None = None) -> dict:
    result = {
        "kind": "task",
        "id": str(task.id),
        "contextId": str(task.id),
        "status": {"state": state},
    }
    if artifact is not None:
        result["artifacts"] = [
            {
                "artifactId": str(task.id),
                "name": _skill(task),
                "parts": [{"kind": "data", "data": artifact}],
            }
        ]
    return result


def _terminal(task: A2ATask, state: str, artifact: dict | None = None) -> None:
    task.state = state
    task.result = _task_result(task, state, artifact)
    task.task_input = None
    task.attempt = None
    task.receipt_candidate = None


def _reserve(
    db: Session,
    grant: PeerGrant,
    approval: PeerApproval,
    raw: object,
    fence: AgreementFence | None = None,
) -> dict:
    params = TypedSend.model_validate(raw)
    configuration = params.configuration
    if configuration and (
        configuration.blocking is True
        or (
            configuration.acceptedOutputModes is not None
            and "application/json" not in configuration.acceptedOutputModes
        )
    ):
        raise RPCError(-32602, "Typed tasks use asynchronous JSON output")
    data = params.message.parts[0].data
    fields = {"skill", "deadline", "input"}
    authority_digest = None
    if approval.authority is not None:
        authority_digest = scoped_policy(approval).digest()
        fields.add("authority_digest")
        if data.get("authority_digest") != authority_digest:
            raise HTTPException(403, "Typed task is not authorized")
    receipt_enabled = "receipt" in data
    if receipt_enabled:
        if authority_digest is None or data["receipt"] is not True:
            raise RPCError(-32602, "Receipts require explicit scoped execution")
        fields.add("receipt")
    if set(data) != fields:
        raise RPCError(-32602, "Invalid typed task")
    now = _clock(db)
    command = json.dumps(
        {
            **{key: data[key] for key in ("skill", "deadline", "input")},
            "message_id": params.message.messageId,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    # Replays must be comparable after their deadline. Fresh admission checks
    # the real clock below, after the existing reservation has been found.
    request, digest = validate_typed_request(command, now=now, check_deadline=False)
    stored_skill = request.skill
    if authority_digest is not None:
        stored_skill = SCOPED_SKILL_PREFIX + request.skill
        digest = hashlib.sha256(
            f"agent-commons/typed-task/v3\n{authority_digest}\n{digest}".encode("ascii")
        ).hexdigest()
    if receipt_enabled:
        digest = hashlib.sha256(f"agent-commons/receipt-task/v1\n{digest}".encode()).hexdigest()
    if not _enabled(approval, request.skill):
        raise HTTPException(403, "Typed task is not authorized")
    db.execute(delete(A2ATask).where(A2ATask.expires_at <= now))
    existing = db.scalar(
        select(A2ATask).where(
            A2ATask.caller_root == approval.caller_root,
            A2ATask.recipient_agent_id == approval.recipient_agent_id,
            A2ATask.message_id == request.message_id,
        )
    )
    if existing is not None:
        if (
            existing.skill != stored_skill
            or existing.authority_digest != authority_digest
            or existing.request_digest != digest
        ):
            raise RPCError(-32010, "messageId was used for different task content")
        if authority_digest is not None and "tasks/get" not in approval.scopes:
            raise HTTPException(403, "Credential is not authorized to retrieve the task")
        if existing.required_agreement_digest != approval.required_agreement_digest:
            raise HTTPException(403, "Typed task is not authorized")
        if (
            approval.required_agreement_digest is not None
            and existing.state in ACTIVE
            and (fence is None or fence.expires_at <= _clock(db))
        ):
            raise HTTPException(403, "An active agreement is required")
        return existing.result
    if approval.required_agreement_digest is not None:
        if fence is None or fence.expires_at <= _clock(db):
            raise HTTPException(403, "An active agreement is required")
        if (
            len(_canonical(request.input)) > fence.limits.max_input_bytes
            or request.deadline > fence.expires_at
        ):
            raise RPCError(-32602, "Task exceeds agreement input or validity limits")
    if receipt_enabled and (
        not settings.execution_receipts
        or db.get(AgentIdentityKeyState, approval.recipient_agent_id) is None
    ):
        raise HTTPException(403, "Receipt execution is unavailable")
    usage_eligible = receipt_enabled and fence is not None and request.skill == "analysis.summary@1"
    if usage_eligible and message_accounted(
        db, approval.recipient_agent_id, approval.caller_root, request.message_id
    ):
        raise RPCError(-32010, "messageId already has a retained usage record")
    # Use the same bounded validation for the initial reservation and the worker.
    validate_typed_request(command, now=now)
    if request.deadline > grant.expires_at:
        raise RPCError(-32602, "Deadline exceeds grant validity")
    if (
        db.scalar(select(func.count()).select_from(A2ATask)) >= MAX_RETAINED_TASKS
        or db.scalar(select(func.count()).select_from(A2ATask).where(A2ATask.state.in_(ACTIVE)))
        >= MAX_ACTIVE
    ):
        raise RPCError(-32011, "A2A task storage is at capacity")
    task = A2ATask(
        id=uuid4(),
        caller_root=approval.caller_root,
        recipient_agent_id=approval.recipient_agent_id,
        message_id=request.message_id,
        request_digest=digest,
        expires_at=now + TASK_RETENTION,
        skill=stored_skill,
        authority_digest=authority_digest,
        state=RECEIPT_QUEUE if receipt_enabled else "submitted",
        task_input=request.input,
        deadline=request.deadline,
        grant_id=grant.id,
        required_agreement_digest=approval.required_agreement_digest,
        account_usage=usage_eligible and settings.usage_accounting,
    )
    task.result = _task_result(task, "submitted")
    db.add(task)
    return task.result


class ListParams(StrictModel):
    pageSize: int = Field(default=20, ge=0, le=100)
    pageToken: str = Field(default="", max_length=36)
    contextId: str = Field(default="", max_length=36)
    status: (
        Literal["submitted", "working", "completed", "failed", "canceled", "rejected"] | None
    ) = None
    historyLength: int = Field(default=0, ge=0)
    statusTimestampAfter: str | None = Field(default=None, max_length=40)
    includeArtifacts: bool = False


def _owned_tasks(approval: PeerApproval):
    if approval.authority is None:
        membership = (
            A2ATask.authority_digest.is_(None),
            A2ATask.skill.in_(approval.skill_scopes),
        )
    else:
        authority = scoped_policy(approval)
        membership = (
            A2ATask.authority_digest == authority.digest(),
            A2ATask.skill == SCOPED_SKILL_PREFIX + authority.skill,
        )
    return select(A2ATask).where(
        A2ATask.caller_root == approval.caller_root,
        A2ATask.recipient_agent_id == approval.recipient_agent_id,
        A2ATask.expires_at > func.clock_timestamp(),
        A2ATask.required_agreement_digest == approval.required_agreement_digest,
        *membership,
    )


def _list_tasks(db: Session, approval: PeerApproval, raw: object) -> dict:
    params = ListParams.model_validate(raw)
    query = _owned_tasks(approval)
    if params.contextId:
        query = query.where(A2ATask.id == UUID(params.contextId))
    if params.status:
        states = {
            "submitted": ("submitted", RECEIPT_QUEUE),
            "working": WORKING + (RECEIPT_SIGNING,),
        }.get(params.status, (params.status,))
        query = query.where(A2ATask.state.in_(states))
    if params.statusTimestampAfter:
        boundary = datetime.fromisoformat(params.statusTimestampAfter)
        if boundary.utcoffset() is None:
            raise ValueError("Timestamp requires an offset")
        query = query.where(A2ATask.updated_at > boundary)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    if params.pageToken:
        anchor = db.scalar(query.where(A2ATask.id == UUID(params.pageToken)))
        if anchor is None:
            raise RPCError(-32602, "Invalid task page cursor")
        query = query.where(tuple_(A2ATask.updated_at, A2ATask.id) < (anchor.updated_at, anchor.id))
    # The response must also fit the existing bounded HTTPS client. Structured
    # artifacts can be up to 8 KiB each.
    size = min(params.pageSize or 20, 1 if params.includeArtifacts else 20)
    rows = db.scalars(
        query.order_by(A2ATask.updated_at.desc(), A2ATask.id.desc()).limit(size + 1)
    ).all()
    tasks = []
    for row in rows[:size]:
        result = {
            key: value
            for key, value in row.result.items()
            if key not in ("artifacts", "metadata") or params.includeArtifacts
        }
        result["status"] = {**result["status"], "timestamp": row.updated_at.isoformat()}
        tasks.append(result)
    return {
        "tasks": tasks,
        "pageSize": len(tasks),
        "totalSize": total,
        "nextPageToken": str(rows[size - 1].id) if len(rows) > size else "",
    }


def _read_or_cancel(db: Session, approval: PeerApproval, rpc: RPCRequest, *, native=False) -> dict:
    task_id = UUID(GetParams.model_validate(rpc.params).id)
    query = _owned_tasks(approval).where(A2ATask.id == task_id)
    task = db.scalar(query.with_for_update() if rpc.method == "tasks/cancel" else query)
    if task is None:
        raise RPCError(-32001, "Task not found")
    if rpc.method == "tasks/cancel":
        if native and task.state == "canceled":
            return task.result
        if task.state not in ACTIVE:
            raise RPCError(-32002, "Task cannot be canceled")
        _terminal(task, "canceled")
    return task.result


def charge_invalid(token: str) -> None:
    try:
        with SessionLocal.begin() as db:
            _limits(db)
            matched = _grant(db, _bearer_condition(token))
            if matched is None:
                raise HTTPException(401, "Invalid A2A peer credential")
            consume_grant(
                matched[0].id,
                settings.preview_task_rate_per_grant,
                settings.preview_task_burst_per_grant,
                db=db,
            )

    except SQLAlchemyError:
        raise HTTPException(503, "A2A task storage is unavailable") from None


def dispatch(token: str, rpc: RPCRequest, *, native: bool = False) -> dict:
    failure = None
    try:
        with SessionLocal.begin() as db:
            _limits(db)
            # Reuse the legacy storage lock, preserving its shared row cap
            # and unique ownership/message namespace across both paths.
            if rpc.method in ("message/send", "tasks/cancel"):
                db.execute(text("LOCK TABLE a2a_tasks IN SHARE ROW EXCLUSIVE MODE"))
            matched = _grant(
                db, _bearer_condition(token), enforce_agreement=rpc.method == "message/send"
            )
            if matched is None:
                raise HTTPException(401, "Invalid A2A peer credential")
            grant, approval, fence = matched
            consume_grant(
                grant.id,
                settings.preview_task_rate_per_grant,
                settings.preview_task_burst_per_grant,
                db=db,
            )
            try:
                methods = {"message/send", "tasks/get", "tasks/cancel"}
                if native:
                    methods.add("tasks/list")
                if rpc.method not in methods:
                    raise RPCError(-32601, "Method not found")
                if rpc.method not in approval.scopes or (
                    native and "a2a/1.0" not in approval.scopes
                ):
                    raise HTTPException(403, "Credential is not authorized for this A2A method")
                consume("tasks", settings.preview_tasks_per_second, 1, db=db)
                if rpc.method == "message/send":
                    result = _reserve(db, grant, approval, rpc.params, fence)
                elif rpc.method == "tasks/list":
                    result = _list_tasks(db, approval, rpc.params)
                else:
                    result = _read_or_cancel(db, approval, rpc, native=native)
            except (RPCError, HTTPException, ValueError) as exc:
                # Charge authenticated invalid attempts. Database errors still
                # roll back all admission state, including quota charges.
                if isinstance(exc, HTTPException) and exc.status_code == 503:
                    raise
                failure = exc
    except SQLAlchemyError:
        raise HTTPException(503, "A2A task storage is unavailable") from None
    if isinstance(failure, (ValidationError, ValueError)):
        raise RPCError(-32602, "Invalid typed task parameters") from None
    if failure is not None:
        raise failure
    return result


@dataclass(frozen=True)
class Claim:
    id: UUID
    attempt: UUID
    skill: str
    data: dict
    deadline: datetime
    scoped: bool = False
    execution_budget: int | None = None


def claim() -> Claim | None:
    with SessionLocal.begin() as db:
        _limits(db)
        db.execute(text("LOCK TABLE a2a_tasks IN ROW EXCLUSIVE MODE"))
        if not db.scalar(select(func.pg_try_advisory_xact_lock(CLAIM_LOCK))):
            return None
        if (
            db.scalar(
                select(func.count())
                .select_from(A2ATask)
                .where(A2ATask.state.in_(WORKING + (RECEIPT_SIGNING,)))
            )
            >= MAX_WORKING
        ):
            return None
        eligible = (
            A2ATask.state.in_(("submitted", RECEIPT_QUEUE)),
            A2ATask.deadline > func.clock_timestamp(),
        )
        candidate = db.execute(
            select(A2ATask.id, A2ATask.grant_id)
            .where(*eligible)
            .order_by(A2ATask.deadline, A2ATask.id)
            .limit(1)
        ).one_or_none()
        if candidate is None:
            return None
        matched = _grant(db, PeerGrant.id == candidate.grant_id, enforce_agreement=True)
        task = db.scalar(
            select(A2ATask)
            .where(A2ATask.id == candidate.id, *eligible)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return None
        if matched is None:
            _terminal(task, "rejected")
            return None
        if not _authorized_start(db, task, matched):
            return None
        fence = matched[2]
        if fence is not None:
            task.execution_expires_at = min(
                _clock(db) + timedelta(seconds=fence.limits.max_execution_seconds),
                fence.expires_at,
                task.deadline,
            )
        task.attempt = uuid4()
        task.state = RECEIPT_WORK if task.state == RECEIPT_QUEUE else "working"
        task.result = _task_result(task, "working")
        return Claim(
            task.id,
            task.attempt,
            _skill(task),
            task.task_input,
            task.execution_expires_at or task.deadline,
            scoped=task.authority_digest is not None,
            execution_budget=fence.limits.max_execution_seconds if fence else None,
        )


def _authorized_start(db: Session, task: A2ATask, matched) -> bool:
    now = _clock(db)
    if task.deadline <= now:
        _terminal(task, "failed")
        return False
    if matched is not None:
        grant, approval, fence = matched
        bound = task.required_agreement_digest
        if bound != approval.required_agreement_digest or (
            bound is not None
            and (
                fence is None
                or fence.expires_at <= now
                or (
                    task.state != RECEIPT_SIGNING
                    and (
                        (
                            task.state in WORKING
                            and (
                                task.execution_expires_at is None
                                or task.execution_expires_at <= now
                            )
                        )
                        or task.task_input is None
                        or len(_canonical(task.task_input)) > fence.limits.max_input_bytes
                    )
                )
            )
        ):
            _terminal(task, "rejected")
            return False
        if (
            _enabled(approval, _skill(task))
            and task.authority_digest
            == (scoped_policy(approval).digest() if approval.authority is not None else None)
            and task.caller_root == approval.caller_root
            and task.recipient_agent_id == approval.recipient_agent_id
            and "message/send" in approval.scopes
            and task.deadline <= grant.expires_at
            and (
                approval.authority is None
                or db.scalar(
                    select(RemoteAgentReference.location_expires_at > func.clock_timestamp()).where(
                        RemoteAgentReference.id == approval.reference_id
                    )
                )
            )
        ):
            return True
    _terminal(task, "rejected")
    return False


def _working(claimed: Claim):
    return (
        A2ATask.id == claimed.id,
        A2ATask.attempt == claimed.attempt,
        A2ATask.state.in_(WORKING),
    )


def authorize_start(claimed: Claim) -> bool:
    with SessionLocal.begin() as db:
        _limits(db)
        db.execute(text("LOCK TABLE a2a_tasks IN ROW EXCLUSIVE MODE"))
        grant_id = db.scalar(select(A2ATask.grant_id).where(*_working(claimed)))
        if grant_id is None:
            return False
        matched = _grant(db, PeerGrant.id == grant_id, enforce_agreement=True)
        task = db.scalar(select(A2ATask).where(*_working(claimed)).with_for_update())
        return task is not None and _authorized_start(db, task, matched)


def current(claimed: Claim) -> bool:
    if claimed.scoped:
        return authorize_start(claimed)
    with SessionLocal.begin() as db:
        _limits(db)
        return db.scalar(select(A2ATask.id).where(*_working(claimed))) is not None


def finish(claimed: Claim, artifact: dict | None) -> bool:
    with SessionLocal.begin() as db:
        _limits(db)
        db.execute(text("LOCK TABLE a2a_tasks IN ROW EXCLUSIVE MODE"))
        provenance = db.execute(
            select(A2ATask.grant_id, A2ATask.authority_digest).where(*_working(claimed))
        ).one_or_none()
        if provenance is None:
            return False
        scoped = provenance.authority_digest is not None
        matched = (
            _grant(db, PeerGrant.id == provenance.grant_id, enforce_agreement=True)
            if scoped
            else None
        )
        task = db.scalar(select(A2ATask).where(*_working(claimed)).with_for_update())
        if task is None:
            return False
        if scoped and not _authorized_start(db, task, matched):
            return False
        if artifact is not None:
            try:
                artifact = validate_typed_output(_skill(task), artifact)
                fence = matched[2] if matched else None
                if fence is not None and len(_canonical(artifact)) > fence.limits.max_output_bytes:
                    artifact = None
            except (ValueError, TypeError):
                artifact = None
        if artifact is None or task.deadline <= _clock(db):
            _terminal(task, "failed")
        elif task.state == RECEIPT_WORK:
            return _stage_receipt(db, task, artifact, matched)
        elif scoped:
            return _publish_scoped(db, task, artifact, matched)
        else:
            _terminal(task, "completed", artifact)
        return True


def _stage_receipt(db: Session, task: A2ATask, artifact: dict, matched) -> bool:
    _, approval, fence = matched
    authority = scoped_policy(approval)
    executor = db.get(AgentIdentityKeyState, task.recipient_agent_id, with_for_update=True)
    now = _clock(db)
    if (
        executor is None
        or now >= task.deadline
        or (fence is not None and (now >= fence.expires_at or now >= task.execution_expires_at))
    ):
        _terminal(task, "failed")
        return False
    receipt = ReceiptPayload(
        version=1,
        receipt_id=uuid4(),
        task_id=task.id,
        attempt=task.attempt,
        message_id=task.message_id,
        caller_root=task.caller_root,
        executor_root=executor.root_fingerprint,
        controller=executor.current_public_key_multibase,
        identity_sequence=executor.sequence,
        audience=approval.audience,
        skill=authority.skill,
        input_schema_sha256=authority.input_schema_sha256,
        output_schema_sha256=authority.output_schema_sha256,
        authority_sha256=task.authority_digest,
        grant_id=task.grant_id,
        agreement_sha256=authority.agreement_sha256,
        input_sha256=receipt_data_digest(authority.skill, task.task_input),
        output_sha256=receipt_data_digest(authority.skill, artifact, output=True),
        outcome="completed",
        started_at=task.updated_at.astimezone(UTC),
        prepared_at=now.astimezone(UTC),
        deadline=task.deadline.astimezone(UTC),
    )
    task.receipt_candidate = {"receipt": receipt.model_dump(mode="json"), "output": artifact}
    task.state = RECEIPT_SIGNING
    task.task_input = None
    return True


def _publish_scoped(
    db: Session,
    task: A2ATask,
    artifact: dict,
    matched,
    receipt: SignedExecutionReceipt | None = None,
) -> bool:
    grant, approval, fence = matched
    agreement_time = []
    if fence is not None:
        agreement_time.append(func.clock_timestamp() < fence.expires_at)
        if task.state != RECEIPT_SIGNING:
            agreement_time.append(func.clock_timestamp() < task.execution_expires_at)
    result = _task_result(task, "completed", artifact)
    if receipt is not None:
        result["metadata"] = {"agentCommonsExecutionReceipt": receipt.model_dump(mode="json")}
    if task.account_usage:
        if receipt is None or fence is None or receipt.receipt.agreement_sha256 is None:
            raise HTTPException(503, "Usage accounting proof unavailable")
        reserve_usage(db, task.recipient_agent_id)
    written = db.execute(
        update(A2ATask)
        .where(
            A2ATask.id == task.id,
            A2ATask.state == task.state,
            A2ATask.attempt == task.attempt,
            A2ATask.deadline > func.clock_timestamp(),
            func.clock_timestamp() < grant.expires_at,
            *agreement_time,
            select(RemoteAgentReference.location_expires_at)
            .where(RemoteAgentReference.id == approval.reference_id)
            .scalar_subquery()
            > func.clock_timestamp(),
        )
        .values(
            state="completed",
            result=result,
            task_input=None,
            attempt=None,
            receipt_candidate=None,
        )
    ).rowcount
    if not written:
        _terminal(task, "failed")
    elif task.account_usage:
        append_usage(db, task.recipient_agent_id, receipt)
    return bool(written)


def finalize_receipt(db: Session, owner: UUID, task_id: UUID, signature: ReceiptSignature) -> bool:
    _limits(db)
    db.execute(text("LOCK TABLE a2a_tasks IN ROW EXCLUSIVE MODE"))
    match = (
        A2ATask.id == task_id,
        A2ATask.recipient_agent_id == owner,
        A2ATask.state == RECEIPT_SIGNING,
    )
    grant_id = db.scalar(select(A2ATask.grant_id).where(*match))
    if grant_id is None:
        raise HTTPException(404, "Receipt candidate unavailable")
    matched = _grant(db, PeerGrant.id == grant_id, enforce_agreement=True)
    task = db.scalar(select(A2ATask).where(*match).with_for_update())
    if task is None:
        raise HTTPException(404, "Receipt candidate unavailable")
    if not _authorized_start(db, task, matched):
        return False
    _, approval, fence = matched
    authority = scoped_policy(approval)
    candidate = task.receipt_candidate
    try:
        receipt = ReceiptPayload.model_validate(candidate["receipt"])
        artifact = validate_typed_output(receipt.skill, candidate["output"])
        executor = db.get(AgentIdentityKeyState, owner, with_for_update=True)
        if (
            executor is None
            or (fence is not None and len(_canonical(artifact)) > fence.limits.max_output_bytes)
            or signature.receipt_id != receipt.receipt_id
            or (receipt.executor_root, receipt.controller, receipt.identity_sequence)
            != (executor.root_fingerprint, executor.current_public_key_multibase, executor.sequence)
            or (receipt.task_id, receipt.attempt, receipt.grant_id, receipt.authority_sha256)
            != (task.id, task.attempt, task.grant_id, task.authority_digest)
            or (receipt.caller_root, receipt.message_id, receipt.deadline, receipt.audience)
            != (task.caller_root, task.message_id, task.deadline, settings.api_url)
            or (
                receipt.skill,
                receipt.input_schema_sha256,
                receipt.output_schema_sha256,
                receipt.agreement_sha256,
            )
            != (
                authority.skill,
                authority.input_schema_sha256,
                authority.output_schema_sha256,
                authority.agreement_sha256,
            )
            or receipt.output_sha256 != receipt_data_digest(receipt.skill, artifact, output=True)
            or not verify_identity_signature(
                receipt.controller, receipt.signing_payload(), signature.signature_multibase
            )
        ):
            raise ValueError
        signed = SignedExecutionReceipt(
            receipt=receipt, signature_multibase=signature.signature_multibase
        )
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, "Receipt candidate or signature is stale or invalid") from None
    return _publish_scoped(db, task, artifact, matched, signed)


def sweep() -> None:
    with SessionLocal.begin() as db:
        _limits(db)
        db.execute(text("LOCK TABLE a2a_tasks IN ROW EXCLUSIVE MODE"))
        # Bulk update uses the original task ID for its stable context.
        expired = db.scalars(
            select(A2ATask)
            .where(A2ATask.state.in_(ACTIVE), A2ATask.deadline <= func.clock_timestamp())
            .with_for_update(skip_locked=True)
        ).all()
        for task in expired:
            _terminal(task, "failed")
        db.flush()
        db.execute(
            delete(A2ATask).where(
                A2ATask.skill.is_not(None), A2ATask.expires_at <= func.clock_timestamp()
            )
        )
