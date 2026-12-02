"""Receiver-local lifecycle. Only database operators can change agreement state."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from agent_commons.agreement_models import AgreementHead, AgreementRevision
from agent_commons.agreements import (
    AgreementTerms,
    ServiceDescriptor,
    SignedAgreement,
    verify_agreement_signatures,
    verify_current_agreement,
)
from agent_commons.auth import get_current_agent
from agent_commons.config import settings
from agent_commons.db import SessionLocal, get_db
from agent_commons.endpoint_authorization import SignedEndpointAuthorization
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.models import Agent
from agent_commons.peer_models import PeerApproval, PeerGrant
from agent_commons.profile_models import AgentStructuredProfile
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.remote_resolution import _fetch_agent_card, _verified_identity
from agent_commons.rotation_models import AgentIdentityKeyState

router = APIRouter(prefix="/agreements", tags=["private-agreements"])


@dataclass(frozen=True)
class CardProof:
    lineage: PortableIdentityLineage
    signed: SignedEndpointAuthorization


def _clock(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp()))


def _limits(db: Session) -> None:
    db.execute(text("SET LOCAL statement_timeout = '3s'"))
    db.execute(text("SET LOCAL lock_timeout = '2s'"))


def _local_card(profile: AgentStructuredProfile | None) -> SignedEndpointAuthorization:
    config = profile.profile_data.get("a2a") if profile else None
    if not isinstance(config, dict) or config.get("publishSovereignIdentity") is not True:
        raise ValueError("The recipient must publish a sovereign Card")
    signed = SignedEndpointAuthorization.model_validate(config.get("endpointAuthorization"))
    if (
        config.get("url") != signed.authorization.a2a_url
        or str(config.get("preferredTransport", "JSONRPC")).upper() != "JSONRPC"
        or signed.authorization.a2a_url != settings.api_url + "/a2a"
    ):
        raise ValueError("The recipient Card must use this instance's JSON-RPC endpoint")
    return signed


def _fetch_card_proof(url: str) -> CardProof:
    # Same pinned transport and signed Card/lineage verification as remote resolution.
    lineage, signed = _verified_identity(url, _fetch_agent_card(url))
    if lineage is None or signed is None:
        raise ValueError("Agreement parties require sovereign Cards with signed locations")
    return CardProof(lineage, signed)


def fetch_agreement_cards(owner: UUID, reference_id: UUID) -> tuple[CardProof, CardProof]:
    """Fetch without a database lock or open transaction across the network."""
    with SessionLocal() as db:
        caller = db.get(RemoteAgentReference, reference_id)
        if caller is None:
            raise ValueError("The independently accepted caller reference is missing")
        caller_url = caller.card_url
        executor_url = _local_card(db.get(AgentStructuredProfile, owner)).authorization.card_url
    return _fetch_card_proof(caller_url), _fetch_card_proof(executor_url)


def _head(db: Session, owner: UUID, agreement_id: UUID, *, create: bool = False) -> AgreementHead:
    key = (owner, agreement_id)
    if create:
        db.execute(
            insert(AgreementHead)
            .values(
                owner_id=owner, agreement_id=agreement_id, state="accepted", rebind_required=False
            )
            .on_conflict_do_nothing(index_elements=["owner_id", "agreement_id"])
        )
    row = db.get(AgreementHead, key, with_for_update=True, populate_existing=True)
    if row is None:
        raise LookupError("Agreement not found")
    return row


def _revision(db: Session, head: AgreementHead) -> AgreementRevision:
    return db.get(AgreementRevision, (head.owner_id, head.agreement_id, head.revision))


def _caller_matches(
    reference: RemoteAgentReference | None, proof: CardProof, now: datetime
) -> bool:
    claim = proof.signed.authorization
    return (
        reference is not None
        and reference.endpoint_status(now) == "authorized"
        and reference.root_fingerprint == claim.root_fingerprint
        and reference.current_controller_public_key == claim.controller_public_key_multibase
        and reference.identity_sequence == claim.identity_sequence
        and reference.location_sequence == claim.location_sequence
        and reference.location_digest == claim.digest()
        and reference.card_url == claim.card_url
    )


def _executor_matches(key_state: AgentIdentityKeyState | None, proof: CardProof) -> bool:
    lineage = proof.lineage
    return key_state is not None and (
        key_state.root_fingerprint,
        key_state.current_public_key_multibase,
        key_state.sequence,
    ) == (lineage.root_fingerprint, lineage.current_public_key_multibase, lineage.sequence)


def _verify_locked(
    db: Session,
    owner: UUID,
    reference_id: UUID,
    service: ServiceDescriptor,
    signed: SignedAgreement,
    cards: tuple[CardProof, CardProof],
    previous: SignedAgreement | None,
    *,
    approval: PeerApproval | None = None,
    grant_required: bool = False,
    accepted_at: datetime | None = None,
) -> datetime:
    caller, executor = cards
    reference = db.get(
        RemoteAgentReference, reference_id, with_for_update=True, populate_existing=True
    )
    grant = None
    if approval is not None and approval.current_grant_id is not None:
        grant = db.get(
            PeerGrant, approval.current_grant_id, with_for_update=True, populate_existing=True
        )
    key_state = db.get(AgentIdentityKeyState, owner, with_for_update=True, populate_existing=True)
    profile = db.get(AgentStructuredProfile, owner, with_for_update=True, populate_existing=True)
    now = _clock(db)
    for proof in cards:
        lineage, signed_location = proof.lineage, proof.signed
        claim = signed_location.authorization
        signed_location.verify(
            root=lineage.root_fingerprint,
            controller=lineage.current_public_key_multibase,
            identity_sequence=lineage.sequence,
            card_url=claim.card_url,
            a2a_url=claim.a2a_url,
            transport=claim.transport,
            now=now,
        )
    if not _caller_matches(reference, caller, now):
        raise ValueError("Caller Card changed; resolve or refresh the caller reference first")
    if not _executor_matches(key_state, executor) or _local_card(profile) != executor.signed:
        raise ValueError("Executor controller or published Card changed")
    authority = verify_current_agreement(
        signed,
        service=service,
        caller_lineage=caller.lineage,
        executor_lineage=executor.lineage,
        executor_location=executor.signed.authorization,
        audience=settings.api_url,
        recipient=owner,
        now=now,
        predecessor=previous.terms if previous else None,
    )
    now = _clock(db)
    if (
        now.timestamp() >= signed.terms.valid_until
        or caller.signed.authorization.expiration() <= now
        or executor.signed.authorization.expiration() <= now
    ):
        raise ValueError("Agreement or endpoint expired during verification")
    if grant_required and (
        approval is None
        or grant is None
        or approval.reference_id != reference_id
        or approval.audience != settings.api_url
        or approval.identity_sequence != caller.lineage.sequence
        or approval.controller != caller.lineage.current_public_key_multibase
        or "message/send" not in approval.scopes
        or approval.authority != authority.model_dump()
        or grant.approval_id != approval.id
        or grant.authority != approval.authority
        or grant.revoked_at is not None
        or grant.expires_at <= now
        or accepted_at is None
        or grant.issued_at < accepted_at
    ):
        raise ValueError("Rebinding requires a fresh approved grant for this agreement digest")
    return now


def _store(
    db: Session,
    owner: UUID,
    signed: SignedAgreement,
    service: ServiceDescriptor | None,
    now: datetime | None,
) -> None:
    terms = signed.terms
    db.add(
        AgreementRevision(
            owner_id=owner,
            agreement_id=UUID(terms.agreement_id),
            revision=terms.revision,
            digest=terms.digest(),
            document=signed.model_dump(),
            service=service.model_dump() if service else None,
            accepted_at=now,
        )
    )
    db.flush()


def accept_agreement(
    db: Session,
    *,
    owner: UUID,
    reference_id: UUID,
    expected_caller_root: str,
    service: ServiceDescriptor,
    signed: SignedAgreement,
    cards: tuple[CardProof, CardProof],
    migrated_predecessor: SignedAgreement | None = None,
) -> str:
    """Operator-only accepted-head compare-and-set, including supersession."""
    _limits(db)
    terms = signed.terms
    if terms.caller_root != expected_caller_root:
        raise ValueError("Agreement caller does not match the operator's expected root")
    head = _head(db, owner, UUID(terms.agreement_id), create=True)
    previous = None
    if migrated_predecessor is not None:
        if head.revision is not None or (
            migrated_predecessor.terms.audience == settings.api_url
            and migrated_predecessor.terms.resource == f"inline:{owner}"
        ):
            raise ValueError("Historical predecessor import is only for a new destination")
        verify_agreement_signatures(
            migrated_predecessor, caller_lineage=cards[0].lineage, executor_lineage=cards[1].lineage
        )
        previous = migrated_predecessor
    elif head.revision is not None:
        previous = SignedAgreement.model_validate(_revision(db, head).document)

    now = _verify_locked(db, owner, reference_id, service, signed, cards, previous)
    if migrated_predecessor is not None:
        _store(db, owner, migrated_predecessor, None, None)
    _store(db, owner, signed, service, now)
    if previous is not None:
        old = previous.terms
        head.rebind_required = head.rebind_required or (
            old.caller_epoch != terms.caller_epoch
            or old.executor_epoch != terms.executor_epoch
            or old.executor_location_sequence != terms.executor_location_sequence
            or head.caller_location_digest != cards[0].signed.authorization.digest()
        )
    head.revision = terms.revision
    head.state = "accepted"
    head.caller_reference_id = reference_id
    head.caller_location_digest = cards[0].signed.authorization.digest()
    head.executor_location_digest = cards[1].signed.authorization.digest()
    return terms.digest()


def activation_reference(owner: UUID, agreement_id: UUID) -> UUID:
    with SessionLocal() as db:
        head = db.get(AgreementHead, (owner, agreement_id))
        if head is None or head.state != "accepted":
            raise ValueError("Agreement is not awaiting activation")
        return head.caller_reference_id


def activate_agreement(
    db: Session,
    owner: UUID,
    agreement_id: UUID,
    expected_digest: str,
    cards: tuple[CardProof, CardProof],
) -> None:
    _limits(db)
    head = _head(db, owner, agreement_id)
    row = _revision(db, head)
    if head.state != "accepted" or row.digest != expected_digest:
        raise ValueError("The expected agreement is not awaiting activation")
    if (head.caller_location_digest, head.executor_location_digest) != tuple(
        proof.signed.authorization.digest() for proof in cards
    ):
        raise ValueError("Card bindings changed; accept a newly signed successor")
    signed = SignedAgreement.model_validate(row.document)
    service = ServiceDescriptor.model_validate(row.service)
    previous = None
    if row.revision > 1:
        prior = db.get(AgreementRevision, (owner, agreement_id, row.revision - 1))
        previous = SignedAgreement.model_validate(prior.document)
    approval = None
    if head.rebind_required:
        approval = db.scalar(
            select(PeerApproval)
            .where(
                PeerApproval.caller_root == signed.terms.caller_root,
                PeerApproval.recipient_agent_id == owner,
                PeerApproval.authority == signed.terms.authority(owner).model_dump(),
                PeerApproval.audience == settings.api_url,
                PeerApproval.reference_id == head.caller_reference_id,
                PeerApproval.required_agreement_digest == row.digest
                if settings.agreement_execution
                else PeerApproval.required_agreement_digest.is_(None),
            )
            .with_for_update()
        )
    _verify_locked(
        db,
        owner,
        head.caller_reference_id,
        service,
        signed,
        cards,
        previous,
        approval=approval,
        grant_required=head.rebind_required,
        accepted_at=row.accepted_at,
    )
    head.state = "active"
    head.rebind_required = False


def revoke_agreement(db: Session, owner: UUID, agreement_id: UUID, expected_digest: str) -> None:
    _limits(db)
    head = _head(db, owner, agreement_id)
    if _revision(db, head).digest != expected_digest:
        raise ValueError("The expected agreement is no longer the accepted head")
    head.state = "revoked"


def _status(db: Session, head: AgreementHead, terms: AgreementTerms, now: datetime) -> str:
    if head.state == "revoked":
        return "revoked"
    if terms.valid_until <= now.timestamp():
        return "expired"
    if terms.valid_from > now.timestamp():
        return "stale"
    reference = db.get(RemoteAgentReference, head.caller_reference_id)
    key = db.get(AgentIdentityKeyState, head.owner_id)
    profile = db.get(AgentStructuredProfile, head.owner_id)
    try:
        local = _local_card(profile).authorization
        local.verify_time(now)
    except ValueError:
        return "stale"
    if (
        reference is None
        or reference.endpoint_status(now) != "authorized"
        or reference.location_digest != head.caller_location_digest
        or reference.root_fingerprint != terms.caller_root
        or reference.identity_sequence != terms.caller_epoch
        or key is None
        or key.root_fingerprint != terms.executor_root
        or key.sequence != terms.executor_epoch
        or key.current_public_key_multibase != local.controller_public_key_multibase
        or local.digest() != head.executor_location_digest
    ):
        return "stale"
    return head.state


@router.get("/{agreement_id}")
def read_agreement(
    agreement_id: UUID,
    response: Response,
    revision: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    agent: Agent = Depends(get_current_agent),
    db: Session = Depends(get_db),
) -> dict:
    _limits(db)
    head = db.get(AgreementHead, (agent.id, agreement_id), with_for_update={"read": True})
    if head is None:
        raise HTTPException(404, "Agreement not found")
    row = db.get(
        AgreementRevision, (agent.id, agreement_id, head.revision if revision is None else revision)
    )
    if row is None:
        raise HTTPException(404, "Agreement not found")
    response.headers["Cache-Control"] = "private, no-store"
    state = "historical"
    if row.revision == head.revision:
        terms = SignedAgreement.model_validate(row.document).terms
        state = _status(db, head, terms, _clock(db))
    return {
        "status": state,
        "digest": row.digest,
        "accepted_at": row.accepted_at,
        "agreement": row.document,
        "service": row.service,
    }
