"""Transaction-local agreement fences for the existing scoped task engine."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from agent_commons.agreement_lifecycle import _clock, _local_card, _status
from agent_commons.agreement_models import AgreementHead, AgreementRevision
from agent_commons.agreements import AgreementTerms, ExecutionLimits, SignedAgreement
from agent_commons.authority import ExecutionAuthority
from agent_commons.config import settings
from agent_commons.peer_models import PeerApproval
from agent_commons.profile_models import AgentStructuredProfile
from agent_commons.remote_models import RemoteAgentReference
from agent_commons.rotation_models import AgentIdentityKeyState


@dataclass(frozen=True)
class AgreementFence:
    expires_at: datetime
    limits: ExecutionLimits


def lock_agreement(db: Session, recipient: UUID, digest: str) -> AgreementHead | None:
    return db.scalar(
        select(AgreementHead)
        .join(
            AgreementRevision,
            (AgreementRevision.owner_id == AgreementHead.owner_id)
            & (AgreementRevision.agreement_id == AgreementHead.agreement_id)
            & (AgreementRevision.revision == AgreementHead.revision),
        )
        .where(AgreementRevision.owner_id == recipient, AgreementRevision.digest == digest)
        .with_for_update(of=AgreementHead)
        .execution_options(populate_existing=True)
    )


def agreement_terms(
    db: Session, head: AgreementHead, digest: str, caller: str, authority: ExecutionAuthority
) -> AgreementTerms:
    row = db.get(AgreementRevision, (head.owner_id, head.agreement_id, head.revision))
    if row is None or row.digest != digest or row.accepted_at is None:
        raise ValueError("Agreement revision is unavailable")
    terms = SignedAgreement.model_validate(row.document).terms
    if (
        terms.digest() != digest
        or terms.caller_root != caller
        or terms.audience != settings.api_url
        or terms.authority(head.owner_id) != authority
    ):
        raise ValueError("Agreement does not match exact approval authority")
    return terms


def current_fence(
    db: Session,
    head: AgreementHead | None,
    approval: PeerApproval,
    reference: RemoteAgentReference | None,
) -> AgreementFence | None:
    digest = approval.required_agreement_digest
    if (
        not settings.agreement_execution
        or head is None
        or head.state != "active"
        or head.caller_reference_id != approval.reference_id
        or reference is None
    ):
        return None
    try:
        terms = agreement_terms(
            db,
            head,
            digest,
            approval.caller_root,
            ExecutionAuthority.model_validate(approval.authority),
        )
        # Agreement head, approval, caller reference and grant are already locked.
        db.get(AgentIdentityKeyState, head.owner_id, with_for_update=True, populate_existing=True)
        profile = db.get(
            AgentStructuredProfile, head.owner_id, with_for_update=True, populate_existing=True
        )
        now = _clock(db)
        if _status(db, head, terms, now) != "active":
            return None
        return AgreementFence(
            expires_at=min(
                datetime.fromtimestamp(terms.valid_until, UTC),
                reference.location_expires_at,
                _local_card(profile).authorization.expiration(),
            ),
            limits=terms.limits,
        )
    except ValueError:
        return None
