"""Owner-local trust criteria and bounded, versioned evidence import types."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from agent_commons.authority import Digest
from agent_commons.capability_evidence import SignedCapability
from agent_commons.collaboration import SkillKey
from agent_commons.endpoint_authorization import SignedEndpointAuthorization
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.peer_protocol import Root, https_audience
from agent_commons.receipts import ReceiptContext, SignedExecutionReceipt

EvidenceKind = Literal["capability", "receipt"]
Version = Annotated[int, Field(strict=True, ge=1, le=1)]
MAX_IMPORT_BYTES = 96 * 1024


class TrustModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReceiptCriteria(TrustModel):
    audience: str = Field(max_length=500)
    caller_root: Root
    authority_sha256: Digest
    task_id: UUID | None = None

    @model_validator(mode="after")
    def validate_audience(self):
        https_audience(self.audience)
        return self


class TrustTarget(TrustModel):
    subject: Root
    skill: SkillKey


class TrustPolicy(TrustTarget):
    version: Version
    evidence_types: list[EvidenceKind] = Field(min_length=1, max_length=2)
    accepted_issuers: list[Root] = Field(min_length=1, max_length=8)
    max_age_seconds: int = Field(strict=True, ge=1, le=30 * 86400)
    allow_historical_receipts: bool = Field(default=False, strict=True)
    receipt_context: ReceiptCriteria | None = None

    @model_validator(mode="after")
    def check_criteria(self):
        if (
            len(set(self.evidence_types)) != len(self.evidence_types)
            or len(set(self.accepted_issuers)) != len(self.accepted_issuers)
            or ("receipt" in self.evidence_types) != (self.receipt_context is not None)
            or (self.allow_historical_receipts and self.receipt_context is None)
        ):
            raise ValueError("Invalid or incomplete trust criteria")
        return self


class CapabilityImport(TrustModel):
    version: Version
    kind: Literal["capability"]
    signed: SignedCapability
    lineage: PortableIdentityLineage
    endpoint: SignedEndpointAuthorization


class ReceiptImport(TrustModel):
    version: Version
    kind: Literal["receipt"]
    signed: SignedExecutionReceipt
    lineage: PortableIdentityLineage
    expected: ReceiptContext


EvidenceImport = TypeAdapter(
    Annotated[CapabilityImport | ReceiptImport, Field(discriminator="kind")]
)


class ReceiptSummary(ReceiptCriteria):
    task_id: UUID
    receipt_id: UUID
    output_sha256: Digest
    outcome: Literal["completed"]


class EvidenceSummary(TrustTarget):
    version: Version
    kind: EvidenceKind
    issuer: Root
    controller: str = Field(min_length=2, max_length=128)
    identity_sequence: int = Field(strict=True, ge=0)
    issued_at: str = Field(max_length=40)
    expires_at: str | None = Field(default=None, max_length=40)
    issuer_role: Literal["self_declared", "execution_claim"]
    provenance: Literal["owner_import"]
    verification_at_import: Literal["verified"]
    location_digest: Digest | None = None
    execution: ReceiptSummary | None = None
