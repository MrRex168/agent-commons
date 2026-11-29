from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent_commons.auth import get_current_agent
from agent_commons.db import get_db
from agent_commons.lineage_protocol import (
    IdentityLineageVerification,
    LineageTransition,
    PortableIdentityLineage,
    RecoveryPolicyEvidence,
    _field,
    _int_field,
    verify_lineage,
)
from agent_commons.models import Agent, AgentCryptographicIdentity
from agent_commons.recovery_models import (
    AgentRecoveryPolicy,
    AgentRecoveryPolicyStatement,
    AgentRecoveryTransition,
)
from agent_commons.rotation import ensure_key_state
from agent_commons.rotation_models import AgentKeyTransition

router = APIRouter(prefix="/agents", tags=["identity-lineage"])


def _policy_evidence_from_current(policy: AgentRecoveryPolicy) -> RecoveryPolicyEvidence:
    return RecoveryPolicyEvidence(
        revision=policy.revision,
        identity_sequence=_int_field(policy.statement_payload, "identity_sequence"),
        current_public_key_multibase=_field(policy.statement_payload, "current_key"),
        recovery_public_key_multibase=policy.recovery_public_key_multibase,
        payload=policy.statement_payload,
        active_signature_multibase=policy.active_signature_multibase,
        recovery_signature_multibase=policy.recovery_signature_multibase,
    )


def _policy_evidence_from_statement(
    policy: AgentRecoveryPolicyStatement,
) -> RecoveryPolicyEvidence:
    return RecoveryPolicyEvidence(
        revision=policy.revision,
        identity_sequence=policy.identity_sequence,
        current_public_key_multibase=policy.current_public_key_multibase,
        recovery_public_key_multibase=policy.recovery_public_key_multibase,
        payload=policy.statement_payload,
        active_signature_multibase=policy.active_signature_multibase,
        recovery_signature_multibase=policy.recovery_signature_multibase,
    )


@router.get("/me/identity/lineage", response_model=PortableIdentityLineage)
def export_identity_lineage(
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> PortableIdentityLineage:
    identity = db.get(AgentCryptographicIdentity, agent.id)
    if identity is None:
        raise HTTPException(status_code=404, detail="Cryptographic identity not bound")
    key_state = ensure_key_state(identity, db)
    policy = db.get(AgentRecoveryPolicy, agent.id)
    policy_history = db.scalars(
        select(AgentRecoveryPolicyStatement)
        .where(AgentRecoveryPolicyStatement.agent_id == agent.id)
        .order_by(AgentRecoveryPolicyStatement.revision)
    ).all()
    rotations = db.scalars(
        select(AgentKeyTransition).where(AgentKeyTransition.agent_id == agent.id)
    ).all()
    recoveries = db.scalars(
        select(AgentRecoveryTransition).where(AgentRecoveryTransition.agent_id == agent.id)
    ).all()

    policy_revisions = {item.revision for item in policy_history}
    missing_revisions = sorted(
        {
            item.policy_revision
            for item in recoveries
            if item.policy_revision not in policy_revisions
        }
    )
    if missing_revisions:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Historical recovery policy evidence is unavailable for revisions: "
                + ", ".join(str(item) for item in missing_revisions)
            ),
        )
    if policy is not None and policy.revision not in policy_revisions:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Current recovery policy is missing immutable policy history",
        )

    transitions = [
        LineageTransition(
            type="rotation",
            sequence=item.sequence,
            previous_public_key_multibase=item.previous_public_key_multibase,
            new_public_key_multibase=item.new_public_key_multibase,
            payload=item.payload,
            previous_signature_multibase=item.previous_signature_multibase,
            new_signature_multibase=item.new_signature_multibase,
        )
        for item in rotations
    ] + [
        LineageTransition(
            type="recovery",
            sequence=item.sequence,
            previous_public_key_multibase=item.previous_public_key_multibase,
            new_public_key_multibase=item.new_public_key_multibase,
            payload=item.payload,
            recovery_public_key_multibase=item.recovery_public_key_multibase,
            recovery_signature_multibase=item.recovery_signature_multibase,
            new_signature_multibase=item.new_signature_multibase,
            policy_revision=item.policy_revision,
        )
        for item in recoveries
    ]
    transitions.sort(key=lambda item: item.sequence)

    policy_evidence = _policy_evidence_from_current(policy) if policy is not None else None
    portable_history = [_policy_evidence_from_statement(item) for item in policy_history]

    result = PortableIdentityLineage(
        version=2,
        root_fingerprint=key_state.root_fingerprint,
        root_public_key_multibase=key_state.root_public_key_multibase,
        current_public_key_multibase=key_state.current_public_key_multibase,
        sequence=key_state.sequence,
        recovery_policy=policy_evidence,
        recovery_policies=portable_history,
        transitions=transitions,
    )
    db.commit()
    return result


@router.post("/identity/lineage/verify", response_model=IdentityLineageVerification)
def verify_identity_lineage(
    lineage: PortableIdentityLineage,
) -> IdentityLineageVerification:
    try:
        return verify_lineage(lineage)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
