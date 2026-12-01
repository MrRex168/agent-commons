"""Portable identity lineage wire types and verification shared by the SDK and server."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from agent_commons.identity_crypto import identity_fingerprint, verify_identity_signature


class RecoveryPolicyEvidence(BaseModel):
    revision: int = Field(ge=1)
    identity_sequence: int = Field(ge=0)
    current_public_key_multibase: str
    recovery_public_key_multibase: str
    payload: str
    active_signature_multibase: str
    recovery_signature_multibase: str


class LineageTransition(BaseModel):
    type: Literal["rotation", "recovery"]
    sequence: int = Field(ge=1)
    previous_public_key_multibase: str
    new_public_key_multibase: str
    payload: str
    previous_signature_multibase: str | None = None
    recovery_public_key_multibase: str | None = None
    recovery_signature_multibase: str | None = None
    new_signature_multibase: str
    policy_revision: int | None = None


class PortableIdentityLineage(BaseModel):
    format: Literal["agent-commons-identity-lineage"] = "agent-commons-identity-lineage"
    version: Literal[1, 2] = 2
    root_fingerprint: str
    root_public_key_multibase: str
    current_public_key_multibase: str
    sequence: int = Field(ge=0)
    recovery_policy: RecoveryPolicyEvidence | None = None
    recovery_policies: list[RecoveryPolicyEvidence] = Field(default_factory=list)
    transitions: list[LineageTransition]


class IdentityLineageVerification(BaseModel):
    valid: bool
    root_fingerprint: str
    current_public_key_multibase: str
    sequence: int
    recovery_policy_revision: int | None


def _field(payload: str, name: str) -> str:
    prefix = f"{name}:"
    for line in payload.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :]
    raise ValueError(f"Lineage payload is missing {name}")


def _int_field(payload: str, name: str) -> int:
    try:
        return int(_field(payload, name))
    except ValueError as exc:
        raise ValueError(f"Lineage payload has invalid {name}") from exc


def _verify_policy(
    lineage: PortableIdentityLineage,
    policy: RecoveryPolicyEvidence,
) -> None:
    if _field(policy.payload, "identity") != lineage.root_fingerprint:
        raise ValueError("Recovery policy root identity mismatch")
    if _int_field(policy.payload, "identity_sequence") != policy.identity_sequence:
        raise ValueError("Recovery policy identity sequence mismatch")
    if _int_field(policy.payload, "policy_revision") != policy.revision:
        raise ValueError("Recovery policy revision mismatch")
    if _field(policy.payload, "current_key") != policy.current_public_key_multibase:
        raise ValueError("Recovery policy active key mismatch")
    if _field(policy.payload, "recovery_key") != policy.recovery_public_key_multibase:
        raise ValueError("Recovery policy recovery key mismatch")
    if not verify_identity_signature(
        policy.current_public_key_multibase,
        policy.payload,
        policy.active_signature_multibase,
    ):
        raise ValueError("Invalid recovery policy active-key signature")
    if not verify_identity_signature(
        policy.recovery_public_key_multibase,
        policy.payload,
        policy.recovery_signature_multibase,
    ):
        raise ValueError("Invalid recovery policy possession proof")


def _portable_policies(
    lineage: PortableIdentityLineage,
) -> tuple[dict[int, RecoveryPolicyEvidence], RecoveryPolicyEvidence | None]:
    if lineage.version == 1:
        policies = [lineage.recovery_policy] if lineage.recovery_policy is not None else []
    else:
        policies = list(lineage.recovery_policies)
        if lineage.recovery_policy is not None and all(
            item.revision != lineage.recovery_policy.revision for item in policies
        ):
            policies.append(lineage.recovery_policy)

    policy_by_revision: dict[int, RecoveryPolicyEvidence] = {}
    for policy in policies:
        if policy.revision in policy_by_revision:
            raise ValueError("Duplicate recovery policy revision in portable lineage")
        _verify_policy(lineage, policy)
        policy_by_revision[policy.revision] = policy

    current_policy = lineage.recovery_policy
    if lineage.version == 2:
        if policy_by_revision:
            latest = policy_by_revision[max(policy_by_revision)]
            if current_policy is None:
                raise ValueError("Lineage v2 is missing current recovery policy evidence")
            if current_policy.model_dump() != latest.model_dump():
                raise ValueError("Current recovery policy is not the latest portable revision")
        elif current_policy is not None:
            raise ValueError("Lineage v2 current recovery policy lacks immutable history")

    return policy_by_revision, current_policy


def verify_lineage(lineage: PortableIdentityLineage) -> IdentityLineageVerification:
    if identity_fingerprint(lineage.root_public_key_multibase) != lineage.root_fingerprint:
        raise ValueError("Root fingerprint does not match root public key")

    policies, current_policy = _portable_policies(lineage)
    current_key = lineage.root_public_key_multibase
    current_sequence = 0
    keys_at_sequence = {0: current_key}

    for transition in sorted(lineage.transitions, key=lambda item: item.sequence):
        if transition.sequence != current_sequence + 1:
            raise ValueError("Identity transition sequence is not contiguous")
        if transition.previous_public_key_multibase != current_key:
            raise ValueError("Identity transition previous key mismatch")
        if _field(transition.payload, "identity") != lineage.root_fingerprint:
            raise ValueError("Identity transition root mismatch")
        if _int_field(transition.payload, "sequence") != transition.sequence:
            raise ValueError("Identity transition sequence mismatch")
        if _field(transition.payload, "new_key") != transition.new_public_key_multibase:
            raise ValueError("Identity transition new key mismatch")

        if transition.type == "rotation":
            if not transition.previous_signature_multibase:
                raise ValueError("Rotation transition missing previous-key signature")
            if _field(transition.payload, "previous_key") != current_key:
                raise ValueError("Rotation transition previous key payload mismatch")
            if not verify_identity_signature(
                current_key,
                transition.payload,
                transition.previous_signature_multibase,
            ):
                raise ValueError("Invalid rotation authorization")
        else:
            if transition.policy_revision is None:
                raise ValueError("Recovery transition is missing policy revision")
            policy = policies.get(transition.policy_revision)
            if policy is None:
                raise ValueError("Recovery transition lacks exact portable policy evidence")
            policy_key = keys_at_sequence.get(policy.identity_sequence)
            if policy_key != policy.current_public_key_multibase:
                raise ValueError("Recovery policy is not anchored to verified key history")
            if transition.recovery_public_key_multibase != policy.recovery_public_key_multibase:
                raise ValueError("Recovery transition uses wrong recovery key")
            if not transition.recovery_signature_multibase:
                raise ValueError("Recovery transition missing recovery signature")
            if _field(transition.payload, "revoked_key") != current_key:
                raise ValueError("Recovery transition revoked key mismatch")
            if _int_field(transition.payload, "policy_revision") != policy.revision:
                raise ValueError("Recovery transition policy revision mismatch")
            if not verify_identity_signature(
                policy.recovery_public_key_multibase,
                transition.payload,
                transition.recovery_signature_multibase,
            ):
                raise ValueError("Invalid recovery authorization")

        if not verify_identity_signature(
            transition.new_public_key_multibase,
            transition.payload,
            transition.new_signature_multibase,
        ):
            raise ValueError("Invalid new-key possession proof")
        current_key = transition.new_public_key_multibase
        current_sequence = transition.sequence
        keys_at_sequence[current_sequence] = current_key

    for policy in policies.values():
        policy_key = keys_at_sequence.get(policy.identity_sequence)
        if policy_key != policy.current_public_key_multibase:
            raise ValueError("Recovery policy is not anchored to verified key history")

    if current_sequence != lineage.sequence:
        raise ValueError("Lineage sequence does not match verified history")
    if current_key != lineage.current_public_key_multibase:
        raise ValueError("Current public key does not match verified history")

    return IdentityLineageVerification(
        valid=True,
        root_fingerprint=lineage.root_fingerprint,
        current_public_key_multibase=current_key,
        sequence=current_sequence,
        recovery_policy_revision=current_policy.revision if current_policy else None,
    )


def bound_evidence_lineage(lineage: PortableIdentityLineage) -> None:
    if len(lineage.transitions) > 64 or len(lineage.recovery_policies) > 64:
        raise ValueError("Lineage exceeds trust verification limits")
    entries = [*lineage.transitions, *lineage.recovery_policies]
    if lineage.recovery_policy is not None:
        entries.append(lineage.recovery_policy)
    if any(
        len(value) > (128 if name.endswith("_multibase") else 4096)
        for entry in [lineage, *entries]
        for name, value in entry.model_dump(exclude_none=True).items()
        if name.endswith("_multibase") or name == "payload"
    ):
        raise ValueError("Lineage exceeds trust verification limits")
