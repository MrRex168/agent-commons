"""Versioned controller self-declarations for local collaboration contracts."""

import hashlib
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agent_commons.collaboration import SkillKey, _canonical, registry
from agent_commons.endpoint_authorization import (
    FUTURE_TOLERANCE_SECONDS,
    MAX_IDENTITY_SEQUENCE,
    MAX_VALIDITY_SECONDS,
    EndpointAuthorization,
)
from agent_commons.identity_crypto import verify_identity_signature
from agent_commons.lineage_protocol import PortableIdentityLineage, verify_lineage

EXTENSION_PREFIX = "urn:agent-commons:extension:capability-evidence:"
EXTENSION_URI = EXTENSION_PREFIX + "v1"
DOMAIN = "agent-commons:capability-evidence:v1"
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Root = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class CapabilityIssuer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["self"]
    root: Root
    key_purpose: Literal["sovereign-controller"]
    public_key_multibase: str = Field(min_length=2, max_length=128)
    identity_sequence: int = Field(ge=0, le=MAX_IDENTITY_SEQUENCE)


class CapabilityDeclaration(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=1, le=1)
    subject_root: Root
    issuer: CapabilityIssuer
    skill: SkillKey
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    scope: Literal["advertise"]
    location_sha256: Digest
    issued_at: int = Field(ge=0, le=253402300799)
    expires_at: int = Field(ge=0, le=253402300799)

    def signing_payload(self) -> str:
        return DOMAIN + "\n" + _canonical(self.model_dump()).decode("utf-8")


def schema_digests(key: str) -> tuple[str, str]:
    skill = registry.get(key)
    return (
        hashlib.sha256(_canonical(skill.input_model.model_json_schema())).hexdigest(),
        hashlib.sha256(_canonical(skill.output_model.model_json_schema())).hexdigest(),
    )


class SignedCapability(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    declaration: CapabilityDeclaration
    signature_multibase: str = Field(min_length=2, max_length=128)


class CapabilityVerification(BaseModel):
    signed: SignedCapability
    status: Literal["current_self_declaration", "historical_signature"]
    compromise_status: Literal["unknown"] = "unknown"


def verify_capability(
    signed: SignedCapability,
    lineage: PortableIdentityLineage,
    location: EndpointAuthorization,
    *,
    now: datetime,
    allow_historical: bool = False,
) -> CapabilityVerification:
    """Verify against an independently authenticated location and known lineage."""
    verify_lineage(lineage)
    return _verify(signed, lineage, location, now, allow_historical=allow_historical)


def _verify(
    signed: SignedCapability,
    lineage: PortableIdentityLineage,
    location: EndpointAuthorization,
    now: datetime,
    *,
    allow_historical: bool = False,
) -> CapabilityVerification:
    claim = signed.declaration
    issuer = claim.issuer
    root = lineage.root_fingerprint
    if claim.subject_root != root or issuer.root != root:
        raise ValueError("Capability subject and self-issuer must match the verified root")
    if issuer.identity_sequence > lineage.sequence:
        raise ValueError("Unknown capability issuer sequence")
    historical = issuer.identity_sequence < lineage.sequence
    if historical and not allow_historical:
        raise ValueError("Capability issuer is no longer the current controller")
    key = (
        lineage.root_public_key_multibase
        if issuer.identity_sequence == 0
        else next(
            t.new_public_key_multibase
            for t in lineage.transitions
            if t.sequence == issuer.identity_sequence
        )
    )
    if issuer.public_key_multibase != key:
        raise ValueError("Capability issuer key does not match the verified controller")
    if (claim.input_schema_sha256, claim.output_schema_sha256) != schema_digests(claim.skill):
        raise ValueError("Capability does not match the local versioned skill schema")
    if (
        not 0 < claim.expires_at - claim.issued_at <= MAX_VALIDITY_SECONDS
        or claim.issued_at > now.timestamp() + FUTURE_TOLERANCE_SECONDS
        or claim.expires_at <= now.timestamp()
    ):
        raise ValueError("Invalid capability validity period")
    location.verify_time(now)
    if (
        location.root_fingerprint != root
        or location.controller_public_key_multibase != key
        or location.identity_sequence != issuer.identity_sequence
        or location.digest() != claim.location_sha256
        or claim.issued_at < location.issued_at
        or claim.expires_at > location.expires_at
    ):
        raise ValueError("Capability does not match the supplied signed location")
    if not verify_identity_signature(key, claim.signing_payload(), signed.signature_multibase):
        raise ValueError("Invalid capability signature")
    return CapabilityVerification(
        signed=signed, status="historical_signature" if historical else "current_self_declaration"
    )


class CapabilityEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=1, le=1)
    declarations: list[SignedCapability] = Field(min_length=1, max_length=8)

    def verify(
        self, lineage: PortableIdentityLineage, location: EndpointAuthorization, *, now: datetime
    ) -> list[CapabilityVerification]:
        verify_lineage(lineage)
        if len({item.declaration.skill for item in self.declarations}) != len(self.declarations):
            raise ValueError("Duplicate capability declarations")
        return [_verify(item, lineage, location, now) for item in self.declarations]


evidence_skills = TypeAdapter(Annotated[list[SkillKey], Field(max_length=8)])
