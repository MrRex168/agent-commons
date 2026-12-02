import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_commons.agreements import (
    MAX_DOCUMENT_BYTES,
    AgreementTerms,
    ExecutionLimits,
    ServiceDescriptor,
    SignedAgreement,
    sign_agreement,
    verify_agreement_signatures,
    verify_current_agreement,
    verify_successor,
)
from agent_commons.authority import inline_authority
from agent_commons.capability_evidence import schema_digests
from agent_commons.client import _sign, public_multikey
from agent_commons.endpoint_authorization import EndpointAuthorization
from agent_commons.identity_crypto import identity_fingerprint
from agent_commons.lineage_protocol import LineageTransition, PortableIdentityLineage

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TS = int(NOW.timestamp())
ORIGIN = "https://worker.example"
RECIPIENT = UUID(int=1)
SKILL = "analysis.summary@1"


def identity(seed):
    key = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
    multikey = public_multikey(key)
    return key, PortableIdentityLineage(
        root_fingerprint=identity_fingerprint(multikey),
        root_public_key_multibase=multikey,
        current_public_key_multibase=multikey,
        sequence=0,
        transitions=[],
    )


@pytest.fixture
def example():
    caller, caller_lineage = identity(1)
    executor, executor_lineage = identity(2)
    input_digest, output_digest = schema_digests(SKILL)
    schemas = dict(input_schema_sha256=input_digest, output_schema_sha256=output_digest)
    limits = ExecutionLimits(max_input_bytes=1024, max_output_bytes=512, max_execution_seconds=5)
    service = ServiceDescriptor(
        version=1,
        service_id="summary",
        revision=1,
        provider_root=executor_lineage.root_fingerprint,
        skill=SKILL,
        execution="isolated-inline",
        supported_limits=limits,
        **schemas,
    )
    terms = AgreementTerms(
        version=1,
        agreement_id=str(UUID(int=2)),
        revision=1,
        supersedes_sha256=None,
        service_sha256=service.digest(),
        caller_root=caller_lineage.root_fingerprint,
        executor_root=executor_lineage.root_fingerprint,
        caller_epoch=0,
        executor_epoch=0,
        audience=ORIGIN,
        executor_location_sequence=1,
        skill=SKILL,
        purpose="inline-summary",
        resource=f"inline:{RECIPIENT}",
        limits=limits,
        valid_from=TS,
        valid_until=TS + 60,
        **schemas,
    )
    context = dict(
        service=service,
        caller_lineage=caller_lineage,
        executor_lineage=executor_lineage,
        executor_location=EndpointAuthorization(
            version=1,
            root_fingerprint=terms.executor_root,
            controller_public_key_multibase=public_multikey(executor),
            identity_sequence=0,
            location_sequence=1,
            card_url=ORIGIN + "/card",
            a2a_url=ORIGIN + "/a2a",
            transport="JSONRPC",
            issued_at=TS,
            expires_at=TS + 120,
        ),
        audience=ORIGIN,
        recipient=RECIPIENT,
        now=NOW,
        predecessor=None,
    )
    return terms, caller, executor, context


def bilateral(terms, caller, executor):
    return SignedAgreement(
        terms=terms,
        caller_signature=sign_agreement(terms, "caller", caller),
        executor_signature=sign_agreement(terms, "executor", executor),
    )


def test_vectors_and_existing_authority_binding(example):
    terms, caller, executor, context = example
    signed = bilateral(terms, caller, executor)
    assert terms.digest() == "4bfba9fbee17a7855918e7129e31ac9346bd83e3f25b8bfced33b83a4b054fe0"
    assert (
        context["service"].digest()
        == "75f48567f7c53e23b9bb0ecaab5a15a498086e8833a29464369986ef463aa23d"
    )
    signature = (
        "z3cqRq4feeKE1vDhJLWKzLy46GJuxKpE7rkJw7eN28Fc4yDSFsj2K7uhV73ZaTYXrvFM9AXMump3qgaMo1PTFG4H4"
    )
    assert signed.caller_signature == signature
    reordered = json.dumps(dict(reversed(list(terms.model_dump().items()))), indent=1).encode()
    assert AgreementTerms.from_wire(reordered).digest() == terms.digest()
    parsed = SignedAgreement.from_wire(signed.model_dump_json().encode())
    assert parsed == signed
    authority = verify_current_agreement(parsed, **context)
    assert authority == inline_authority(RECIPIENT, SKILL, terms.digest())


@pytest.mark.parametrize(
    "replacement",
    [
        {"version": 2},
        {"version": True},
        {"version": 1.0},
        {"revision": 2},
        {"supersedes_sha256": "7" * 64},
        {"skill": "report.markdown@1"},
        {"input_schema_sha256": "1" * 64},
        {"output_schema_sha256": "2" * 64},
        {"purpose": "inline-report"},
        {"resource": "inline:*"},
        {"audience": "https://user:secret@worker.example"},
        {"audience": ORIGIN + "/"},
        {"limits": {"max_input_bytes": 10, "max_output_bytes": 10, "max_execution_seconds": 21}},
        {"valid_until": TS},
        {"valid_until": TS + 604801},
        {"credentials": "unexpected"},
    ],
)
def test_rejects_invalid_terms(example, replacement):
    terms, *_ = example
    with pytest.raises(ValueError):
        AgreementTerms.from_wire(json.dumps(terms.model_dump() | replacement).encode())


@pytest.mark.parametrize(
    "raw",
    [
        b" " * (MAX_DOCUMENT_BYTES + 1),
        b'{"version":1,"version":1}',
        b'{"terms":{"version":1,"version":1}}',
        b"\xff",
        b"[",
        b"[" * 1500 + b"]" * 1500,
        b"null",
        b"{}{}",
        b'{"version":NaN}',
    ],
)
def test_rejects_invalid_wire(raw):
    with pytest.raises(ValueError):
        SignedAgreement.from_wire(raw)


def test_wrong_signer_role_tampering_and_lineage(example):
    terms, caller, executor, context = example
    signed = bilateral(terms, caller, executor)
    for invalid in (
        signed.model_copy(update={"caller_signature": sign_agreement(terms, "caller", executor)}),
        signed.model_copy(update={"caller_signature": sign_agreement(terms, "executor", caller)}),
        signed.model_copy(update={"executor_signature": signed.caller_signature}),
        signed.model_copy(update={"caller_signature": "z" + "1" * 64}),
        signed.model_copy(update={"terms": terms.model_copy(update={"valid_until": TS + 30})}),
        bilateral(
            terms.model_copy(update={"caller_root": identity(3)[1].root_fingerprint}),
            caller,
            executor,
        ),
        bilateral(terms.model_copy(update={"caller_epoch": 1}), caller, executor),
    ):
        with pytest.raises(ValueError):
            verify_current_agreement(invalid, **context)
    with pytest.raises(ValueError):
        verify_current_agreement(signed, **(context | {"caller_lineage": identity(3)[1]}))


@pytest.mark.parametrize(
    "change",
    [
        {"audience": "https://other.example"},
        {"recipient": UUID(int=4)},
        {"now": NOW - timedelta(seconds=1)},
        {"now": NOW + timedelta(seconds=60)},
        {"now": NOW.replace(tzinfo=None)},
    ],
)
def test_bilateral_signature_does_not_validate_wrong_current_context(example, change):
    terms, caller, executor, context = example
    with pytest.raises(ValueError):
        verify_current_agreement(bilateral(terms, caller, executor), **(context | change))


def test_descriptor_and_agreement_limit_binding(example):
    terms, caller, executor, context = example
    service = context["service"]
    with pytest.raises(ValueError):
        ServiceDescriptor.model_validate(service.model_dump() | {"skill": "analysis.summary@2"})
    with pytest.raises(ValueError):
        ServiceDescriptor.model_validate(service.model_dump() | {"input_schema_sha256": "1" * 64})
    with pytest.raises(ValueError):
        verify_current_agreement(
            bilateral(terms, caller, executor),
            **(context | {"service": service.model_copy(update={"revision": 2})}),
        )
    excess = terms.limits.model_copy(update={"max_input_bytes": 1025})
    with pytest.raises(ValueError, match="supported limits"):
        verify_current_agreement(
            bilateral(terms.model_copy(update={"limits": excess}), caller, executor),
            **context,
        )


def test_rotation_preserves_attribution_and_requires_fresh_signatures(example):
    terms, caller, executor, context = example
    lineage = context["caller_lineage"]
    new_key, new_identity = identity(3)
    new_public = new_identity.root_public_key_multibase
    payload = "\n".join(
        (
            f"identity:{lineage.root_fingerprint}",
            "sequence:1",
            f"previous_key:{public_multikey(caller)}",
            f"new_key:{new_public}",
        )
    )
    transition = LineageTransition(
        type="rotation",
        sequence=1,
        previous_public_key_multibase=public_multikey(caller),
        new_public_key_multibase=new_public,
        payload=payload,
        previous_signature_multibase=_sign(caller, payload),
        new_signature_multibase=_sign(new_key, payload),
    )
    rotated = lineage.model_copy(
        update=dict(sequence=1, transitions=[transition], current_public_key_multibase=new_public)
    )
    signed = bilateral(terms, caller, executor)
    verify_agreement_signatures(
        signed, caller_lineage=rotated, executor_lineage=context["executor_lineage"]
    )
    current = context | {"caller_lineage": rotated}
    with pytest.raises(ValueError, match="current controllers"):
        verify_current_agreement(signed, **current)
    successor = terms.model_copy(
        update=dict(revision=2, supersedes_sha256=terms.digest(), caller_epoch=1)
    )
    with pytest.raises(ValueError):
        verify_current_agreement(
            bilateral(successor, caller, executor), **(current | {"predecessor": terms})
        )
    verify_current_agreement(
        bilateral(successor, new_key, executor), **(current | {"predecessor": terms})
    )


def test_migration_requires_successor_and_independently_accepted_parent(example):
    terms, caller, executor, context = example
    destination = "https://destination.example"
    recipient = UUID(int=10)
    moved = context["executor_location"].model_copy(
        update=dict(
            a2a_url=destination + "/a2a", card_url=destination + "/card", location_sequence=2
        )
    )
    moved_context = context | dict(
        audience=destination, recipient=recipient, executor_location=moved
    )
    with pytest.raises(ValueError, match="receiver location"):
        verify_current_agreement(bilateral(terms, caller, executor), **moved_context)
    successor = terms.model_copy(
        update=dict(
            revision=2,
            supersedes_sha256=terms.digest(),
            executor_location_sequence=2,
            audience=destination,
            resource=f"inline:{recipient}",
        )
    )
    with pytest.raises(ValueError, match="accepted predecessor"):
        verify_current_agreement(bilateral(successor, caller, executor), **moved_context)
    assert verify_current_agreement(
        bilateral(successor, caller, executor), **(moved_context | {"predecessor": terms})
    ) == inline_authority(recipient, SKILL, successor.digest())
    for change in (
        {"revision": 3},
        {"supersedes_sha256": "0" * 64},
        {"agreement_id": str(UUID(int=5))},
        {"executor_location_sequence": 1},
        {"caller_root": identity(3)[1].root_fingerprint},
    ):
        with pytest.raises(ValueError):
            verify_successor(successor.model_copy(update=change), terms)
