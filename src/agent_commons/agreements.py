"""Offline service and agreement documents. Verification confers no authority."""

import json
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

import base58
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_commons.authority import Digest, ExecutionAuthority, inline_authority
from agent_commons.capability_evidence import Root, schema_digests
from agent_commons.collaboration import _canonical, _unique_object, registry
from agent_commons.endpoint_authorization import (
    MAX_IDENTITY_SEQUENCE,
    MAX_LOCATION_SEQUENCE,
    MAX_VALIDITY_SECONDS,
    EndpointAuthorization,
)
from agent_commons.identity_crypto import decode_ed25519_multikey, verify_identity_signature
from agent_commons.lineage_protocol import (
    PortableIdentityLineage,
    bound_evidence_lineage,
    verify_lineage,
)
from agent_commons.peer_protocol import https_audience

SKILL = "analysis.summary@1"
MAX_DOCUMENT_BYTES = 4096
SERVICE_DOMAIN = b"agent-commons/service-descriptor/v1\n"
AGREEMENT_DOMAIN = b"agent-commons/agreement-terms/v1\n"
Role = Literal["caller", "executor"]
Version = Annotated[int, Field(ge=1, le=1)]
Revision = Annotated[int, Field(ge=1, le=2**31 - 1)]
Epoch = Annotated[int, Field(ge=0, le=MAX_IDENTITY_SEQUENCE)]
Timestamp = Annotated[int, Field(ge=0, le=253402300799)]
Signature = Annotated[str, Field(pattern=r"^z[1-9A-HJ-NP-Za-km-z]{1,90}$")]


class AgreementDocument(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )

    @classmethod
    def from_wire(cls, raw: bytes) -> Self:
        """Accept UTF-8 JSON objects with unique members and a bounded byte length."""
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise ValueError("Agreement protocol document exceeds the byte limit")
        try:
            return cls.model_validate(
                json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            )
        except (ValueError, RecursionError):
            raise ValueError("Invalid agreement protocol document") from None


class ExecutionLimits(AgreementDocument):
    max_input_bytes: int = Field(gt=0, le=registry.get(SKILL).max_input_bytes)
    max_output_bytes: int = Field(gt=0, le=registry.get(SKILL).max_output_bytes)
    max_execution_seconds: int = Field(gt=0, le=registry.get(SKILL).max_execution_seconds)


class ServiceDescriptor(AgreementDocument):
    version: Version
    service_id: str = Field(pattern=r"^[a-z][a-z0-9._-]{0,63}$")
    revision: Revision
    provider_root: Root
    skill: Literal["analysis.summary@1"]
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    execution: Literal["isolated-inline"]
    supported_limits: ExecutionLimits

    @model_validator(mode="after")
    def check_schemas(self) -> Self:
        if (self.input_schema_sha256, self.output_schema_sha256) != schema_digests(self.skill):
            raise ValueError("Service schemas must match the local skill contract")
        return self

    def digest(self) -> str:
        return sha256(SERVICE_DOMAIN + _canonical(self.model_dump())).hexdigest()


class AgreementTerms(AgreementDocument):
    version: Version
    agreement_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    revision: Revision
    supersedes_sha256: Digest | None
    service_sha256: Digest
    caller_root: Root
    executor_root: Root
    caller_epoch: Epoch
    executor_epoch: Epoch
    audience: str = Field(max_length=253)
    executor_location_sequence: int = Field(ge=1, le=MAX_LOCATION_SEQUENCE)
    skill: Literal["analysis.summary@1"]
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    purpose: Literal["inline-summary"]
    resource: str = Field(pattern=r"^inline:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    limits: ExecutionLimits
    valid_from: Timestamp
    valid_until: Timestamp

    @field_validator("audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("Use an ASCII canonical HTTPS audience")
        return https_audience(value)

    @model_validator(mode="after")
    def check_terms(self) -> Self:
        if self.caller_root == self.executor_root:
            raise ValueError("Agreement parties must be distinct")
        if (self.revision == 1) != (self.supersedes_sha256 is None):
            raise ValueError("Only the first revision may omit a predecessor")
        if not 0 < self.valid_until - self.valid_from <= MAX_VALIDITY_SECONDS:
            raise ValueError("Invalid agreement validity interval")
        if (self.input_schema_sha256, self.output_schema_sha256) != schema_digests(self.skill):
            raise ValueError("Agreement schemas must match the local skill contract")
        return self

    def digest(self) -> str:
        return sha256(AGREEMENT_DOMAIN + _canonical(self.model_dump())).hexdigest()

    def authority(self, recipient: UUID) -> ExecutionAuthority:
        """Derive the existing authority value for an independently expected recipient."""
        result = inline_authority(recipient, self.skill, self.digest())
        if (self.resource, self.purpose) != (result.resource, result.purpose):
            raise ValueError("Agreement does not match the expected recipient or purpose")
        return result


class SignedAgreement(AgreementDocument):
    terms: AgreementTerms
    caller_signature: Signature
    executor_signature: Signature


def signing_payload(terms: AgreementTerms, role: Role) -> str:
    if role not in ("caller", "executor"):
        raise ValueError("Unknown agreement signer role")
    return f"agent-commons/agreement-signature/v1/{role}\n{terms.digest()}"


def sign_agreement(terms: AgreementTerms, role: Role, key: Ed25519PrivateKey) -> str:
    """Run locally with one party's controller key."""
    payload = signing_payload(AgreementTerms.model_validate(terms), role)
    return "z" + base58.b58encode(key.sign(payload.encode("ascii"))).decode("ascii")


def _controller(lineage: PortableIdentityLineage, root: str, epoch: int) -> str:
    bound_evidence_lineage(lineage)
    verified = verify_lineage(lineage)
    if verified.root_fingerprint != root or epoch > verified.sequence:
        raise ValueError("Agreement signer does not match independently accepted lineage")
    if epoch == 0:
        return lineage.root_public_key_multibase
    return next(
        item.new_public_key_multibase for item in lineage.transitions if item.sequence == epoch
    )


def verify_agreement_signatures(
    signed: SignedAgreement,
    *,
    caller_lineage: PortableIdentityLineage,
    executor_lineage: PortableIdentityLineage,
) -> None:
    """Verify historical attribution against accepted lineage, without an eligibility verdict."""
    signed = SignedAgreement.model_validate(signed)
    terms = signed.terms
    caller_key = _controller(caller_lineage, terms.caller_root, terms.caller_epoch)
    executor_key = _controller(executor_lineage, terms.executor_root, terms.executor_epoch)
    if decode_ed25519_multikey(caller_key) == decode_ed25519_multikey(executor_key):
        raise ValueError("Agreement parties must use distinct controller keys")
    if not verify_identity_signature(
        caller_key, signing_payload(terms, "caller"), signed.caller_signature
    ):
        raise ValueError("Invalid caller agreement signature")
    if not verify_identity_signature(
        executor_key, signing_payload(terms, "executor"), signed.executor_signature
    ):
        raise ValueError("Invalid executor agreement signature")


def verify_successor(terms: AgreementTerms, predecessor: AgreementTerms | None) -> None:
    """Check against the independently accepted head, or None for a first revision."""
    terms = AgreementTerms.model_validate(terms)
    if predecessor is None:
        if terms.revision != 1:
            raise ValueError("Agreement successor requires an accepted predecessor")
        return
    predecessor = AgreementTerms.model_validate(predecessor)
    if (
        terms.supersedes_sha256 != predecessor.digest()
        or terms.revision != predecessor.revision + 1
        or terms.agreement_id != predecessor.agreement_id
        or terms.caller_root != predecessor.caller_root
        or terms.executor_root != predecessor.executor_root
        or terms.caller_epoch < predecessor.caller_epoch
        or terms.executor_epoch < predecessor.executor_epoch
        or terms.executor_location_sequence < predecessor.executor_location_sequence
        or (
            (terms.audience, terms.resource) != (predecessor.audience, predecessor.resource)
            and terms.executor_location_sequence <= predecessor.executor_location_sequence
        )
    ):
        raise ValueError("Agreement revision does not follow the accepted predecessor")


def verify_current_agreement(
    signed: SignedAgreement,
    *,
    service: ServiceDescriptor,
    caller_lineage: PortableIdentityLineage,
    executor_lineage: PortableIdentityLineage,
    executor_location: EndpointAuthorization,
    audience: str,
    recipient: UUID,
    now: datetime,
    predecessor: AgreementTerms | None,
) -> ExecutionAuthority:
    """Verify current bindings using independently accepted inputs. Never mint a grant."""
    verify_agreement_signatures(
        signed, caller_lineage=caller_lineage, executor_lineage=executor_lineage
    )
    service = ServiceDescriptor.model_validate(service)
    terms = signed.terms
    verify_successor(terms, predecessor)
    if now.utcoffset() is None or not terms.valid_from <= now.timestamp() < terms.valid_until:
        raise ValueError("Agreement is outside its validity interval")
    if (terms.caller_epoch, terms.executor_epoch) != (
        caller_lineage.sequence,
        executor_lineage.sequence,
    ):
        raise ValueError("Agreement requires signatures from both current controllers")
    executor_location.verify_time(now)
    if (
        terms.audience != https_audience(audience)
        or executor_location.root_fingerprint != terms.executor_root
        or executor_location.controller_public_key_multibase
        != executor_lineage.current_public_key_multibase
        or executor_location.identity_sequence != terms.executor_epoch
        or executor_location.location_sequence != terms.executor_location_sequence
        or executor_location.transport != "JSONRPC"
        or not executor_location.a2a_url.startswith(audience + "/")
    ):
        raise ValueError("Agreement does not match the current receiver location")
    if (
        terms.service_sha256 != service.digest()
        or terms.executor_root != service.provider_root
        or any(
            value > getattr(service.supported_limits, name)
            for name, value in terms.limits.model_dump().items()
        )
    ):
        raise ValueError("Agreement does not match the expected service or supported limits")
    return terms.authority(recipient)
