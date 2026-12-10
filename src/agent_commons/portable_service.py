"""Non-executable service identity and historical evidence for portable services."""

import json
from hashlib import sha256
from typing import Annotated, ClassVar, Literal, Self

import base58
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_commons.agreements import MAX_VALIDITY_SECONDS, Role, Signature, _controller
from agent_commons.authority import Digest
from agent_commons.collaboration import MAX_INPUT, MAX_OUTPUT, _canonical, _unique_object
from agent_commons.identity_crypto import decode_ed25519_multikey, verify_identity_signature
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.peer_protocol import Root, https_audience

MAX_SCHEMA_BYTES = 8192
MAX_EVIDENCE_BYTES = 65536
Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Timestamp = Annotated[int, Field(ge=0, le=253402300799)]
Epoch = Annotated[int, Field(ge=0, le=2**31 - 1)]
Revision = Annotated[int, Field(ge=1, le=2**31 - 1)]
Version = Annotated[int, Field(strict=True, ge=1, le=1)]


def _bounded_json(value: object, remaining_depth: int = 24) -> None:
    # Canonical bytes are portable for this bounded, integer-only JSON profile.
    if remaining_depth < 0:
        raise ValueError("Portable service document is too deeply nested")
    if value is None or type(value) in (bool, str):
        return
    if type(value) is int and abs(value) < 2**53:
        return
    if type(value) is list:
        for item in value:
            _bounded_json(item, remaining_depth - 1)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _bounded_json(item, remaining_depth - 1)
        return
    raise ValueError("Portable services require bounded integer-only JSON")


def _document_bytes(value: object, limit: int) -> bytes:
    _bounded_json(value)
    encoded = _canonical(value)
    if len(encoded) > limit:
        raise ValueError("Portable service document exceeds its byte limit")
    return encoded


class PortableDocument(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )

    @classmethod
    def from_wire(cls, raw: bytes) -> Self:
        if len(raw) > MAX_EVIDENCE_BYTES:
            raise ValueError("Portable service evidence exceeds its byte limit")
        try:
            parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            _bounded_json(parsed)
            return cls.model_validate(parsed)
        except (ValueError, RecursionError):
            raise ValueError("Invalid portable service evidence") from None


class DigestedDocument(PortableDocument):
    domain: ClassVar[str]

    def signing_payload(self) -> str:
        return self.domain + "\n" + _canonical(self.model_dump()).decode("utf-8")

    def digest(self) -> str:
        return sha256(self.signing_payload().encode()).hexdigest()


class Limits(PortableDocument):
    max_input_bytes: int = Field(ge=1, le=MAX_INPUT)
    max_output_bytes: int = Field(ge=1, le=MAX_OUTPUT)
    max_execution_seconds: int = Field(ge=1, le=60)


class PortableServiceDescriptor(DigestedDocument):
    domain = "agent-commons/portable-service-descriptor/v1"

    version: Version
    provider_root: Root
    service_id: str = Field(pattern=r"^[a-z][a-z0-9._-]{0,63}$")
    revision: Revision
    artifact_sha256: Digest
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    limits: Limits
    isolation_profile: Literal["agent-commons/isolated-service/v1"]


# A closed structural JSON Schema profile. No references, regular expressions,
# branching, format hooks, or executable validators are interpreted.
_SCHEMA_KEYS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength"},
    "integer": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def _check_schema(schema: dict) -> None:
    kind = schema.get("type") if type(schema) is dict else None
    if (
        not isinstance(kind, str)
        or kind not in _SCHEMA_KEYS
        or schema.keys() - ({"type"} | _SCHEMA_KEYS[kind])
    ):
        raise ValueError("Unsupported portable service schema keyword or type")
    if kind == "object":
        properties = schema.get("properties")
        if type(properties) is not dict or schema.get("additionalProperties") is not False:
            raise ValueError("Portable object schemas must declare and close their properties")
        required = schema.get("required", [])
        if type(required) is not list or any(
            type(key) is not str or key not in properties for key in required
        ):
            raise ValueError("Portable service required properties must be declared")
        for prop in properties.values():
            _check_schema(prop)
    if kind == "array":
        _check_schema(schema.get("items"))


def schema_digest(schema: dict) -> str:
    encoded = _document_bytes(schema, MAX_SCHEMA_BYTES)
    _check_schema(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("Invalid portable service schema") from None
    return sha256(b"agent-commons/portable-service-schema/v1\n" + encoded).hexdigest()


class PortableAgreementTerms(DigestedDocument):
    domain = "agent-commons/portable-service-agreement/v1"

    version: Version
    agreement_id: Identifier
    revision: Revision
    supersedes_sha256: Digest | None
    service_sha256: Digest
    caller_root: Root
    provider_root: Root
    caller_epoch: Epoch
    provider_epoch: Epoch
    recipient: Identifier
    audience: str = Field(max_length=253)
    location_sequence: Annotated[int, Field(ge=1, lt=2**53)]
    limits: Limits
    valid_from: Timestamp
    valid_until: Timestamp

    @field_validator("audience")
    @classmethod
    def check_audience(cls, value: str) -> str:
        return https_audience(value)

    @model_validator(mode="after")
    def check_terms(self) -> Self:
        if (
            self.caller_root == self.provider_root
            or (self.revision == 1) != (self.supersedes_sha256 is None)
            or not 0 < self.valid_until - self.valid_from <= MAX_VALIDITY_SECONDS
        ):
            raise ValueError("Invalid portable service agreement terms")
        return self

    def signature_payload(self, role: Role) -> str:
        if role not in ("caller", "executor"):
            raise ValueError("Unknown portable agreement signer role")
        return f"{self.domain}/{role}\n{self.digest()}"


def _sign(payload: str, key: Ed25519PrivateKey) -> str:
    return "z" + base58.b58encode(key.sign(payload.encode())).decode("ascii")


def sign_portable_agreement(
    terms: PortableAgreementTerms, role: Role, key: Ed25519PrivateKey
) -> str:
    return _sign(terms.signature_payload(role), key)


class SignedPortableAgreement(PortableDocument):
    terms: PortableAgreementTerms
    caller_signature: Signature
    provider_signature: Signature


class PortableApproval(DigestedDocument):
    domain = "agent-commons/portable-service-approval/v1"

    version: Version
    approval_id: Identifier
    agreement_sha256: Digest
    service_sha256: Digest
    scopes: Literal["send-and-get"]
    expires_at: Timestamp


class PortableGrant(DigestedDocument):
    domain = "agent-commons/portable-service-grant/v1"

    version: Version
    grant_id: Identifier
    approval_sha256: Digest
    issued_at: Timestamp
    expires_at: Timestamp


class PortableReservation(DigestedDocument):
    domain = "agent-commons/portable-service-reservation/v1"

    version: Version
    task_id: Identifier
    message_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    grant_sha256: Digest
    input_sha256: Digest
    reserved_at: Timestamp
    deadline: Timestamp


class PortableAttempt(DigestedDocument):
    domain = "agent-commons/portable-service-attempt/v1"

    version: Version
    attempt_id: Identifier
    reservation_sha256: Digest
    started_at: Timestamp


class PortableReceipt(DigestedDocument):
    domain = "agent-commons/portable-service-receipt/v1"

    version: Version
    receipt_id: Identifier
    attempt_sha256: Digest
    output_sha256: Digest
    prepared_at: Timestamp
    outcome: Literal["completed"]


def sign_portable_receipt(receipt: PortableReceipt, key: Ed25519PrivateKey) -> str:
    return _sign(receipt.signing_payload(), key)


def payload_digest(
    data: object, schema: dict, limit: int, direction: Literal["input", "output"]
) -> str:
    encoded = _document_bytes(data, limit)
    if not Draft202012Validator(schema).is_valid(data):
        raise ValueError("Portable service payload does not match its schema")
    return sha256(f"agent-commons/portable-service-{direction}/v1\n".encode() + encoded).hexdigest()


class PortableServiceEvidence(PortableDocument):
    descriptor: PortableServiceDescriptor
    input_schema: dict
    output_schema: dict
    agreement: SignedPortableAgreement
    approval: PortableApproval
    grant: PortableGrant
    reservation: PortableReservation
    attempt: PortableAttempt
    receipt: PortableReceipt
    receipt_signature: Signature


def verify_portable_agreement(
    agreement: SignedPortableAgreement,
    descriptor: PortableServiceDescriptor,
    input_schema: dict,
    output_schema: dict,
    *,
    caller_lineage: PortableIdentityLineage,
    provider_lineage: PortableIdentityLineage,
) -> None:
    """Verify historical attribution and schemas from retained documents."""
    agreement = SignedPortableAgreement.model_validate(agreement)
    descriptor = PortableServiceDescriptor.model_validate(descriptor)
    terms = agreement.terms
    if (
        terms.provider_root != descriptor.provider_root
        or terms.service_sha256 != descriptor.digest()
        or schema_digest(input_schema) != descriptor.input_schema_sha256
        or schema_digest(output_schema) != descriptor.output_schema_sha256
        or any(
            value > getattr(descriptor.limits, name)
            for name, value in terms.limits.model_dump().items()
        )
    ):
        raise ValueError("Portable service agreement binding mismatch")
    caller_key = _controller(caller_lineage, terms.caller_root, terms.caller_epoch)
    provider_key = _controller(provider_lineage, terms.provider_root, terms.provider_epoch)
    if (
        decode_ed25519_multikey(caller_key) == decode_ed25519_multikey(provider_key)
        or not verify_identity_signature(
            caller_key, terms.signature_payload("caller"), agreement.caller_signature
        )
        or not verify_identity_signature(
            provider_key, terms.signature_payload("executor"), agreement.provider_signature
        )
    ):
        raise ValueError("Invalid portable agreement controller signature")


def verify_portable_service_evidence(
    evidence: PortableServiceEvidence,
    *,
    caller_lineage: PortableIdentityLineage,
    provider_lineage: PortableIdentityLineage,
    input_data: object,
    output_data: object,
) -> None:
    """Validate historical claims against supplied context, without authorizing execution."""
    evidence = PortableServiceEvidence.model_validate(evidence)
    _document_bytes(evidence.model_dump(), MAX_EVIDENCE_BYTES)
    service, agreement = evidence.descriptor, evidence.agreement
    terms, approval, grant = agreement.terms, evidence.approval, evidence.grant
    reservation, attempt, receipt = evidence.reservation, evidence.attempt, evidence.receipt
    verify_portable_agreement(
        agreement,
        service,
        evidence.input_schema,
        evidence.output_schema,
        caller_lineage=caller_lineage,
        provider_lineage=provider_lineage,
    )
    if (
        approval.agreement_sha256 != terms.digest()
        or approval.service_sha256 != service.digest()
        or grant.approval_sha256 != approval.digest()
        or reservation.grant_sha256 != grant.digest()
        or attempt.reservation_sha256 != reservation.digest()
        or receipt.attempt_sha256 != attempt.digest()
    ):
        raise ValueError("Portable service evidence binding mismatch")
    provider_key = _controller(provider_lineage, terms.provider_root, terms.provider_epoch)
    if not verify_identity_signature(
        provider_key, receipt.signing_payload(), evidence.receipt_signature
    ):
        raise ValueError("Invalid portable receipt controller signature")
    if not (
        terms.valid_from
        <= grant.issued_at
        <= reservation.reserved_at
        <= attempt.started_at
        <= receipt.prepared_at
        < reservation.deadline
        <= grant.expires_at
        <= approval.expires_at
        <= terms.valid_until
        and grant.expires_at - grant.issued_at <= 86400
        and receipt.prepared_at - attempt.started_at <= terms.limits.max_execution_seconds
    ):
        raise ValueError("Invalid portable service evidence time bounds")
    if (
        payload_digest(input_data, evidence.input_schema, terms.limits.max_input_bytes, "input")
        != reservation.input_sha256
        or payload_digest(
            output_data, evidence.output_schema, terms.limits.max_output_bytes, "output"
        )
        != receipt.output_sha256
    ):
        raise ValueError("Portable service payload digest mismatch")
