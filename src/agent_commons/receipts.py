"""Portable, controller-signed execution claims and offline verification."""

from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from agent_commons.authority import Digest, ExecutionAuthority, inline_authority
from agent_commons.collaboration import SkillKey, _canonical, registry
from agent_commons.identity_crypto import verify_identity_signature
from agent_commons.lineage_protocol import PortableIdentityLineage, verify_lineage
from agent_commons.peer_protocol import Root, https_audience


class ReceiptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    receipt_id: UUID
    task_id: UUID
    attempt: UUID
    message_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    caller_root: Root
    executor_root: Root
    controller: str = Field(min_length=2, max_length=128)
    identity_sequence: Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
    audience: str = Field(max_length=500)
    skill: SkillKey
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    authority_sha256: Digest
    grant_id: UUID
    agreement_sha256: Digest | None
    input_sha256: Digest
    output_sha256: Digest
    outcome: Literal["completed"]
    started_at: AwareDatetime
    prepared_at: AwareDatetime
    deadline: AwareDatetime

    @model_validator(mode="after")
    def check_context(self):
        https_audience(self.audience)
        if not self.started_at <= self.prepared_at < self.deadline:
            raise ValueError("Invalid receipt execution timestamps")
        return self

    def signing_payload(self) -> str:
        return "agent-commons/execution-receipt/v1\n" + _canonical(
            self.model_dump(mode="json")
        ).decode("utf-8")


class ReceiptSignature(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: UUID
    signature_multibase: str = Field(pattern=r"^z[1-9A-HJ-NP-Za-km-z]{1,96}$")


class SignedExecutionReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt: ReceiptPayload
    signature_multibase: str = Field(pattern=r"^z[1-9A-HJ-NP-Za-km-z]{1,96}$")


class ReceiptContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    message_id: str
    caller_root: Root
    executor_root: Root
    audience: str
    grant_id: UUID
    authority: ExecutionAuthority
    input: dict
    output: dict


def receipt_data_digest(skill: str, data: dict, *, output: bool = False) -> str:
    contract = registry.get(skill)
    model = contract.output_model if output else contract.input_model
    return sha256(_canonical(model.model_validate(data).model_dump(mode="json"))).hexdigest()


def verify_receipt_attribution(
    signed: SignedExecutionReceipt, lineage: PortableIdentityLineage
) -> bool:
    """Verify the signed claim and return whether its signer is superseded."""
    verified = verify_lineage(lineage)
    receipt = signed.receipt
    if receipt.executor_root != verified.root_fingerprint:
        raise ValueError("Receipt executor does not match lineage")
    keys = {0: lineage.root_public_key_multibase}
    keys.update(
        {
            transition.sequence: transition.new_public_key_multibase
            for transition in lineage.transitions
        }
    )
    if keys.get(receipt.identity_sequence) != receipt.controller or not verify_identity_signature(
        receipt.controller, receipt.signing_payload(), signed.signature_multibase
    ):
        raise ValueError("Invalid receipt controller or signature")
    return receipt.identity_sequence < verified.sequence


def verify_receipt_authority(receipt: ReceiptPayload, authority: ExecutionAuthority) -> None:
    """Match a descriptor to a signed claim without evaluating grant validity."""
    recipient = UUID(authority.resource.removeprefix("inline:"))
    if authority != inline_authority(recipient, authority.skill, authority.agreement_sha256):
        raise ValueError("Unknown receipt authority or schema")
    if (
        receipt.skill != authority.skill
        or receipt.authority_sha256 != authority.digest()
        or receipt.agreement_sha256 != authority.agreement_sha256
        or receipt.input_schema_sha256 != authority.input_schema_sha256
        or receipt.output_schema_sha256 != authority.output_schema_sha256
    ):
        raise ValueError("Receipt does not match the authority descriptor")


def verify_execution_receipt(
    signed: SignedExecutionReceipt, lineage: PortableIdentityLineage, expected: ReceiptContext
) -> dict[str, object]:
    """Check attribution and caller-supplied context without granting authority."""
    superseded = verify_receipt_attribution(signed, lineage)
    receipt = signed.receipt
    authority = expected.authority
    verify_receipt_authority(receipt, authority)
    fields = {
        "task_id": expected.task_id,
        "message_id": expected.message_id,
        "caller_root": expected.caller_root,
        "executor_root": expected.executor_root,
        "audience": expected.audience,
        "grant_id": expected.grant_id,
        "input_sha256": receipt_data_digest(authority.skill, expected.input),
        "output_sha256": receipt_data_digest(authority.skill, expected.output, output=True),
    }
    if any(getattr(receipt, name) != value for name, value in fields.items()):
        raise ValueError("Receipt does not match expected execution context")
    return {
        "signature_valid": True,
        "context_matches": True,
        "controller_was_superseded": superseded,
        "current_authorization": "not_evaluated",
    }
