from uuid import UUID

import pytest
from test_agreements import TS, identity

from agent_commons.portable_service import (
    MAX_EVIDENCE_BYTES,
    Limits,
    PortableAgreementTerms,
    PortableApproval,
    PortableAttempt,
    PortableGrant,
    PortableReceipt,
    PortableReservation,
    PortableServiceDescriptor,
    PortableServiceEvidence,
    SignedPortableAgreement,
    payload_digest,
    schema_digest,
    sign_portable_agreement,
    sign_portable_receipt,
    verify_portable_agreement,
    verify_portable_service_evidence,
)


def closed_field(name):
    return {
        "type": "object",
        "properties": {name: {"type": "integer"}},
        "additionalProperties": False,
        "required": [name],
    }


@pytest.fixture
def chain():
    caller, caller_lineage = identity(10)
    provider, provider_lineage = identity(20)
    input_schema, output_schema = closed_field("value"), closed_field("double")
    limits = Limits(max_input_bytes=100, max_output_bytes=100, max_execution_seconds=5)
    descriptor = PortableServiceDescriptor(
        version=1,
        provider_root=provider_lineage.root_fingerprint,
        service_id="example.double",
        revision=1,
        artifact_sha256="a" * 64,
        input_schema_sha256=schema_digest(input_schema),
        output_schema_sha256=schema_digest(output_schema),
        limits=limits,
        isolation_profile="agent-commons/isolated-service/v1",
    )
    terms = PortableAgreementTerms(
        version=1,
        agreement_id=str(UUID(int=1)),
        revision=1,
        supersedes_sha256=None,
        service_sha256=descriptor.digest(),
        caller_root=caller_lineage.root_fingerprint,
        provider_root=provider_lineage.root_fingerprint,
        caller_epoch=0,
        provider_epoch=0,
        recipient=str(UUID(int=2)),
        audience="https://provider.example",
        location_sequence=1,
        limits=limits,
        valid_from=TS,
        valid_until=TS + 100,
    )
    approval = PortableApproval(
        version=1,
        approval_id=str(UUID(int=3)),
        agreement_sha256=terms.digest(),
        service_sha256=descriptor.digest(),
        scopes="send-and-get",
        expires_at=TS + 50,
    )
    grant = PortableGrant(
        version=1,
        grant_id=str(UUID(int=4)),
        approval_sha256=approval.digest(),
        issued_at=TS + 1,
        expires_at=TS + 40,
    )
    reservation = PortableReservation(
        version=1,
        task_id=str(UUID(int=5)),
        message_id="msg",
        grant_sha256=grant.digest(),
        reserved_at=TS + 2,
        deadline=TS + 15,
        input_sha256=payload_digest({"value": 3}, input_schema, 100, "input"),
    )
    attempt = PortableAttempt(
        version=1,
        attempt_id=str(UUID(int=6)),
        reservation_sha256=reservation.digest(),
        started_at=TS + 4,
    )
    receipt = PortableReceipt(
        version=1,
        receipt_id=str(UUID(int=7)),
        attempt_sha256=attempt.digest(),
        output_sha256=payload_digest({"double": 6}, output_schema, 100, "output"),
        prepared_at=TS + 5,
        outcome="completed",
    )
    evidence = PortableServiceEvidence(
        descriptor=descriptor,
        input_schema=input_schema,
        output_schema=output_schema,
        agreement=SignedPortableAgreement(
            terms=terms,
            caller_signature=sign_portable_agreement(terms, "caller", caller),
            provider_signature=sign_portable_agreement(terms, "executor", provider),
        ),
        approval=approval,
        grant=grant,
        reservation=reservation,
        attempt=attempt,
        receipt=receipt,
        receipt_signature=sign_portable_receipt(receipt, provider),
    )
    return evidence, {
        "caller_lineage": caller_lineage,
        "provider_lineage": provider_lineage,
        "input_data": {"value": 3},
        "output_data": {"double": 6},
    }


def test_offline_verification_keeps_historical_revision(chain):
    evidence, context = chain
    retained = evidence.model_dump_json().encode()
    assert (
        evidence.descriptor.digest()
        == "24ae7369b940b3d6db08c65aadedb13315d27c47b2d0fe6896586f1d6840bfb2"
    )
    assert (
        evidence.receipt.digest()
        == "e5ff8fed054aad3764976730151f4ae0854fff5ca1fd33940a7b672eaed28718"
    )
    upgraded = evidence.descriptor.model_copy(update={"revision": 2, "artifact_sha256": "b" * 64})
    with pytest.raises(ValueError, match="binding mismatch"):
        verify_portable_service_evidence(
            evidence.model_copy(update={"descriptor": upgraded}), **context
        )
    supplied = PortableServiceEvidence.from_wire(retained)
    verify_portable_agreement(
        supplied.agreement,
        supplied.descriptor,
        supplied.input_schema,
        supplied.output_schema,
        caller_lineage=context["caller_lineage"],
        provider_lineage=context["provider_lineage"],
    )
    verify_portable_service_evidence(supplied, **context)


@pytest.mark.parametrize(
    ("document", "changes"),
    [
        ("descriptor", {"artifact_sha256": "b" * 64}),
        ("approval", {"agreement_sha256": "b" * 64}),
        ("approval", {"approval_id": str(UUID(int=14))}),
        ("grant", {"grant_id": str(UUID(int=15))}),
        ("reservation", {"task_id": str(UUID(int=16))}),
        ("attempt", {"attempt_id": str(UUID(int=17))}),
        ("receipt", {"receipt_id": str(UUID(int=18))}),
        ("receipt", {"attempt_sha256": "b" * 64}),
    ],
)
def test_substituted_document_fails(chain, document, changes):
    evidence, context = chain
    changed = getattr(evidence, document).model_copy(update=changes)
    with pytest.raises(ValueError, match="binding mismatch|controller signature"):
        verify_portable_service_evidence(evidence.model_copy(update={document: changed}), **context)


def test_offline_signers_and_schemas_are_exact(chain):
    evidence, context = chain
    signatures = evidence.agreement.model_copy(
        update={"caller_signature": evidence.agreement.provider_signature}
    )
    for changed in (
        evidence.model_copy(update={"agreement": signatures}),
        evidence.model_copy(update={"input_schema": closed_field("wrong")}),
        evidence.model_copy(update={"output_schema": closed_field("wrong")}),
        evidence.model_copy(update={"receipt_signature": evidence.agreement.provider_signature}),
    ):
        with pytest.raises(ValueError):
            verify_portable_service_evidence(changed, **context)
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_portable_service_evidence(evidence, **(context | {"output_data": {"double": 7}}))
    with pytest.raises(ValueError, match="does not match its schema"):
        verify_portable_service_evidence(evidence, **(context | {"output_data": {"double": "6"}}))
    with pytest.raises(ValueError, match="lineage"):
        verify_portable_service_evidence(
            evidence, **(context | {"provider_lineage": context["caller_lineage"]})
        )


def test_wire_and_schema_limits():
    with pytest.raises(ValueError, match="byte limit"):
        PortableServiceEvidence.from_wire(b" " * (MAX_EVIDENCE_BYTES + 1))
    for wire in (b'{"descriptor":{},"descriptor":{}}', b"[" * 1000):
        with pytest.raises(ValueError, match="Invalid portable service evidence"):
            PortableServiceEvidence.from_wire(wire)
    for schema in (
        {"$ref": "https://example.com/schema"},
        {"type": "string", "pattern": ".*"},
        {"type": "object", "properties": {}, "additionalProperties": True},
    ):
        with pytest.raises(ValueError):
            schema_digest(schema)
