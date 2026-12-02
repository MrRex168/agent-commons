import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import import_module
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_agreements import bilateral, identity
from test_remote_agent_resolution import CARD_URL, _card, _proof

from agent_commons import agreement_lifecycle as lifecycle
from agent_commons.agreement_models import AgreementHead, AgreementRevision
from agent_commons.agreements import AgreementTerms, ExecutionLimits, ServiceDescriptor
from agent_commons.capability_evidence import schema_digests
from agent_commons.client import CommonsError, public_multikey
from agent_commons.config import settings
from agent_commons.db import Base, SessionLocal, engine
from agent_commons.main import app
from agent_commons.models import Agent
from agent_commons.peer_models import PeerApproval, PeerGrant
from agent_commons.profile_models import AgentStructuredProfile
from agent_commons.remote_resolution import _store_reference
from agent_commons.rotation_models import AgentIdentityKeyState
from agent_commons.security import hash_api_key

ORIGIN = "https://receiver.example"
EXECUTOR_CARD = ORIGIN + "/card"
SKILL = "analysis.summary@1"


@pytest.fixture
def setup_agreement(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(settings, "api_url", ORIGIN)
    caller, caller_lineage = identity(1)
    executor, executor_lineage = identity(2)
    owner = uuid4()
    caller_card = _card(caller_lineage.model_dump(), _proof(caller, caller_lineage.model_dump()))
    executor_proof = _proof(
        executor, executor_lineage.model_dump(), card_url=EXECUTOR_CARD, endpoint=ORIGIN + "/a2a"
    )
    executor_card = _card(executor_lineage.model_dump(), executor_proof, endpoint=ORIGIN + "/a2a")
    cards = {CARD_URL: caller_card, EXECUTOR_CARD: executor_card}
    monkeypatch.setattr(
        "agent_commons.remote_resolution._request_card",
        lambda url: cards[url].model_dump_json().encode(),
    )
    with SessionLocal() as db:
        reference = _store_reference(CARD_URL, caller_card, db).id
        now = lifecycle._clock(db)
    with SessionLocal.begin() as db:
        db.add_all(
            (
                Agent(id=owner, name="executor", api_key_hash=hash_api_key("executor-api")),
                Agent(name="other", api_key_hash=hash_api_key("other-api")),
            )
        )
        db.flush()
        db.add(
            AgentIdentityKeyState(
                agent_id=owner,
                root_fingerprint=executor_lineage.root_fingerprint,
                root_public_key_multibase=public_multikey(executor),
                current_public_key_multibase=public_multikey(executor),
                sequence=0,
            )
        )
        db.add(
            AgentStructuredProfile(
                agent_id=owner,
                profile_data={
                    "a2a": {
                        "publishSovereignIdentity": True,
                        "endpointAuthorization": executor_proof,
                        "url": ORIGIN + "/a2a",
                    }
                },
            )
        )
    start = int(now.timestamp())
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
        agreement_id=str(uuid4()),
        revision=1,
        supersedes_sha256=None,
        service_sha256=service.digest(),
        caller_root=caller_lineage.root_fingerprint,
        executor_root=executor_lineage.root_fingerprint,
        caller_epoch=0,
        executor_epoch=0,
        executor_location_sequence=1,
        audience=ORIGIN,
        skill=SKILL,
        purpose="inline-summary",
        resource=f"inline:{owner}",
        limits=limits,
        valid_from=start,
        valid_until=start + 600,
        **schemas,
    )
    return (
        terms,
        caller,
        executor,
        dict(
            owner=owner,
            reference_id=reference,
            expected_caller_root=terms.caller_root,
            service=service,
            cards=lifecycle.fetch_agreement_cards(owner, reference),
        ),
        cards,
    )


def accept(signed, inputs):
    with SessionLocal.begin() as db:
        return lifecycle.accept_agreement(db, signed=signed, **inputs)


def activate(terms, inputs):
    with SessionLocal.begin() as db:
        lifecycle.activate_agreement(
            db, inputs["owner"], UUID(terms.agreement_id), terms.digest(), inputs["cards"]
        )


def revoke(terms, inputs):
    with SessionLocal.begin() as db:
        lifecycle.revoke_agreement(db, inputs["owner"], UUID(terms.agreement_id), terms.digest())


def successor(terms, **changes):
    return terms.model_copy(
        update={
            "revision": terms.revision + 1,
            "supersedes_sha256": terms.digest(),
            **changes,
        }
    )


def test_operator_lifecycle_and_private_rest(setup_agreement):
    terms, caller, executor, inputs, _ = setup_agreement
    accept(bilateral(terms, caller, executor), inputs)
    route = f"/api/v1/agreements/{terms.agreement_id}"
    auth = {"Authorization": "Bearer executor-api"}
    with TestClient(app) as http:
        assert http.get(route).status_code == 401
        assert http.get(route, headers={"Authorization": "Bearer other-api"}).status_code == 404
        pending = http.get(route, headers=auth)
        assert pending.json()["status"] == "accepted"
        assert pending.headers["Cache-Control"] == "private, no-store"
        assert http.get(route + "?revision=2147483648", headers=auth).status_code == 422
        assert http.post(route, headers=auth).status_code == 405
        activate(terms, inputs)
        assert http.get(route, headers=auth).json()["status"] == "active"
        second = successor(terms)
        accept(bilateral(second, caller, executor), inputs)
        with pytest.raises(ValueError, match="no longer"):
            revoke(terms, inputs)
        assert http.get(route, headers=auth).json()["status"] == "accepted"
        assert http.get(route + "?revision=1", headers=auth).json()["status"] == "historical"
        revoke(second, inputs)
        assert http.get(route, headers=auth).json()["status"] == "revoked"
        with pytest.raises(ValueError, match="awaiting activation"):
            activate(second, inputs)


def test_card_signature_wrong_parties_and_recipient(setup_agreement):
    terms, caller, executor, inputs, cards = setup_agreement
    claims = cards[EXECUTOR_CARD].capabilities.extensions[0].params
    claims["endpointAuthorization"]["signature_multibase"] = "z" + "1" * 64
    with pytest.raises(HTTPException, match="Invalid sovereign"):
        lifecycle.fetch_agreement_cards(inputs["owner"], inputs["reference_id"])
    with pytest.raises(ValueError, match="expected root"):
        accept(bilateral(terms, caller, executor), inputs | {"expected_caller_root": "other"})
    for changed in (
        terms.model_copy(update={"resource": f"inline:{uuid4()}"}),
        terms.model_copy(update={"executor_root": identity(3)[1].root_fingerprint}),
    ):
        with pytest.raises(ValueError):
            accept(bilateral(changed, caller, executor), inputs)
    with SessionLocal() as db:
        assert db.scalar(select(AgreementHead)) is None
        assert db.scalar(select(AgreementRevision)) is None


def test_stale_executor_and_database_expiry(setup_agreement, monkeypatch):
    terms, caller, executor, inputs, _ = setup_agreement
    signed = bilateral(terms, caller, executor)
    accept(signed, inputs)
    with SessionLocal.begin() as db:
        state = db.get(AgentIdentityKeyState, inputs["owner"])
        state.sequence = 1
        state.current_public_key_multibase = public_multikey(identity(3)[0])
    with pytest.raises(ValueError, match="controller"):
        activate(terms, inputs)
    with TestClient(app) as http:
        assert (
            http.get(
                f"/api/v1/agreements/{terms.agreement_id}",
                headers={"Authorization": "Bearer executor-api"},
            ).json()["status"]
            == "stale"
        )
    with SessionLocal.begin() as db:
        state = db.get(AgentIdentityKeyState, inputs["owner"])
        state.sequence = 0
        state.current_public_key_multibase = public_multikey(executor)
    monkeypatch.setattr(
        lifecycle, "_clock", lambda db: datetime.fromtimestamp(terms.valid_until, UTC)
    )
    with pytest.raises(ValueError, match="validity interval"):
        activate(terms, inputs)
    with pytest.raises(ValueError, match="validity interval"):
        accept(bilateral(successor(terms), caller, executor), inputs)


def test_migration_requires_signed_parent_and_fresh_grant(setup_agreement):
    terms, caller, executor, inputs, _ = setup_agreement
    parent = terms.model_copy(
        update={"audience": "https://old.example", "resource": f"inline:{uuid4()}"}
    )
    moved = successor(
        parent, audience=ORIGIN, resource=terms.resource, executor_location_sequence=2
    )
    _, old_card = inputs["cards"]
    proof = _proof(
        executor,
        old_card.lineage.model_dump(),
        counter=2,
        card_url=EXECUTOR_CARD,
        endpoint=ORIGIN + "/a2a",
    )
    with SessionLocal.begin() as db:
        profile = db.get(AgentStructuredProfile, inputs["owner"])
        profile.profile_data = {
            "a2a": dict(profile.profile_data["a2a"], endpointAuthorization=proof)
        }
    from agent_commons.endpoint_authorization import SignedEndpointAuthorization

    updated = lifecycle.CardProof(
        old_card.lineage, SignedEndpointAuthorization.model_validate(proof)
    )
    destination = inputs | {"cards": (inputs["cards"][0], updated)}
    signed = bilateral(moved, caller, executor)
    with pytest.raises(ValueError, match="accepted predecessor"):
        accept(signed, destination)
    accept(signed, destination | {"migrated_predecessor": bilateral(parent, caller, executor)})
    with pytest.raises(ValueError, match="fresh approved grant"):
        activate(moved, destination)
    owner = inputs["owner"]
    authority = moved.authority(owner).model_dump()
    approval_id, grant_id = uuid4(), uuid4()
    with SessionLocal.begin() as db:
        now = lifecycle._clock(db)
        db.add(
            PeerApproval(
                id=approval_id,
                reference_id=inputs["reference_id"],
                caller_root=moved.caller_root,
                controller=public_multikey(caller),
                identity_sequence=0,
                recipient_agent_id=owner,
                scopes=["message/send"],
                authority=authority,
                audience=ORIGIN,
                lifetime_hours=1,
                issuance_pending=False,
                current_grant_id=grant_id,
            )
        )
        db.flush()
        db.add(
            PeerGrant(
                id=grant_id,
                approval_id=approval_id,
                token_digest="1" * 64,
                authority=authority,
                issued_at=now - timedelta(minutes=1),
                expires_at=now + timedelta(minutes=10),
            )
        )
    with pytest.raises(ValueError, match="fresh approved grant"):
        activate(moved, destination)
    with SessionLocal.begin() as db:
        db.get(PeerGrant, grant_id).issued_at = lifecycle._clock(db)
    activate(moved, destination)
    with SessionLocal() as db:
        head = db.get(AgreementHead, (owner, UUID(moved.agreement_id)))
        parent_row = db.get(AgreementRevision, (owner, UUID(moved.agreement_id), 1))
        assert head.state == "active"
        assert parent_row.accepted_at is None


def test_simultaneous_activation_and_revocation(setup_agreement):
    terms, caller, executor, inputs, _ = setup_agreement
    accept(bilateral(terms, caller, executor), inputs)

    def activation(barrier):
        barrier.wait()
        try:
            activate(terms, inputs)
        except ValueError:
            return False
        return True

    gate = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        assert sum(job.result() for job in [pool.submit(activation, gate) for _ in range(2)]) == 1

    replacement = successor(terms)
    accept(bilateral(replacement, caller, executor), inputs)
    gate = Barrier(2)

    def revocation():
        gate.wait()
        revoke(replacement, inputs)

    def concurrent_activation():
        gate.wait()
        try:
            activate(replacement, inputs)
        except ValueError as exc:
            assert "awaiting activation" in str(exc)

    with ThreadPoolExecutor(2) as pool:
        operations = [pool.submit(revocation), pool.submit(concurrent_activation)]
        for job in operations:
            job.result()
    with SessionLocal() as db:
        assert db.get(AgreementHead, (inputs["owner"], UUID(terms.agreement_id))).state == "revoked"


def _accept_in_process(signed, inputs, gate, queue):
    engine.dispose(close=False)
    gate.wait(timeout=10)
    try:
        queue.put(accept(signed, inputs))
    except ValueError:
        queue.put("rejected")


def test_competing_successors_across_processes(setup_agreement):
    terms, caller, executor, inputs, _ = setup_agreement
    accept(bilateral(terms, caller, executor), inputs)
    candidates = [successor(terms, valid_until=terms.valid_until - i) for i in (1, 2)]
    ctx = multiprocessing.get_context("fork")
    gate, queue = ctx.Barrier(2), ctx.Queue()
    workers = [
        ctx.Process(
            target=_accept_in_process, args=(bilateral(item, caller, executor), inputs, gate, queue)
        )
        for item in candidates
    ]
    try:
        for process in workers:
            process.start()
        result = [queue.get(timeout=15) for _ in workers]
        assert result.count("rejected") == 1
        with SessionLocal() as db:
            head = db.get(AgreementHead, (inputs["owner"], UUID(terms.agreement_id)))
            assert head.revision == 2
            assert lifecycle._revision(db, head).digest in result
            assert len(db.scalars(select(AgreementRevision)).all()) == 2
    finally:
        for process in workers:
            process.join(timeout=5)
            if process.is_alive():
                process.terminate()
                process.join()
        queue.close()


def test_migration_prevents_revision_mutation_and_unsafe_downgrade(setup_agreement):
    terms, caller, executor, inputs, _ = setup_agreement
    migration = import_module("migrations.versions.0025_agreement_lifecycle")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(text("DROP TABLE agreement_heads, agreement_revisions"))
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
    accept(bilateral(terms, caller, executor), inputs)
    try:
        with (
            engine.begin() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            with pytest.raises(RuntimeError, match="Private agreement history"):
                migration.downgrade()
            with pytest.raises(DBAPIError, match="Agreement revisions are immutable"):
                with connection.begin_nested():
                    connection.execute(text("UPDATE agreement_revisions SET digest = 'changed'"))
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE agreement_heads, agreement_revisions"))
            connection.execute(text("DROP FUNCTION reject_agreement_revision_change()"))


def test_operator_cli_uses_private_files_and_emits_no_terms(setup_agreement, tmp_path, capsys):
    from agent_commons import cli

    terms, caller, executor, inputs, _ = setup_agreement
    document, descriptor = tmp_path / "private.json", tmp_path / "service.json"
    for path, model in (
        (document, bilateral(terms, caller, executor)),
        (descriptor, inputs["service"]),
    ):
        path.write_text(model.model_dump_json())
        path.chmod(0o600)
    parse = cli._parser().parse_args
    accept_args = parse(
        [
            "agreement-accept",
            "--recipient",
            str(inputs["owner"]),
            "--reference",
            str(inputs["reference_id"]),
            "--caller-root",
            terms.caller_root,
            "--service",
            str(descriptor),
            "--document",
            str(document),
        ]
    )
    document.chmod(0o644)
    with pytest.raises(CommonsError, match="private regular files"):
        cli.run(accept_args)
    document.chmod(0o600)
    cli.run(accept_args)
    assert capsys.readouterr().out == f"Accepted agreement: {terms.digest()}\n"
    args = [
        "--recipient",
        str(inputs["owner"]),
        "--agreement",
        terms.agreement_id,
        "--digest",
        terms.digest(),
    ]
    cli.run(parse(["agreement-activate", *args]))
    cli.run(parse(["agreement-revoke", *args]))
    assert capsys.readouterr().out == "Agreement activated.\nAgreement revoked.\n"


def test_caller_location_change_requires_successor_and_fresh_grant(setup_agreement):
    terms, caller, executor, inputs, cards = setup_agreement
    accept(bilateral(terms, caller, executor), inputs)
    activate(terms, inputs)
    lineage = inputs["cards"][0].lineage.model_dump()
    newer = _card(lineage, _proof(caller, lineage, counter=2))
    cards[CARD_URL] = newer
    with SessionLocal() as db:
        _store_reference(CARD_URL, newer, db, expected_id=inputs["reference_id"])
    with TestClient(app) as http:
        result = http.get(
            f"/api/v1/agreements/{terms.agreement_id}",
            headers={"Authorization": "Bearer executor-api"},
        )
        assert result.json()["status"] == "stale"
    new_context = inputs | {
        "cards": lifecycle.fetch_agreement_cards(inputs["owner"], inputs["reference_id"])
    }
    replacement = successor(terms)
    accept(bilateral(replacement, caller, executor), new_context)
    with pytest.raises(ValueError, match="fresh approved grant"):
        activate(replacement, new_context)
