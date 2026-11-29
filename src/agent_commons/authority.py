"""Exact receiver-owned authority for the isolated inline handlers."""

from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from agent_commons.capability_evidence import schema_digests
from agent_commons.collaboration import SkillKey, _canonical

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SCOPED_TOKEN_PREFIX = "a2s_"
SCOPED_SKILL_PREFIX = "v3:"
PURPOSES = {"analysis.summary@1": "inline-summary", "report.markdown@1": "inline-report"}


class ExecutionAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    action: Literal["execute"]
    resource: str = Field(pattern=r"^inline:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    purpose: Literal["inline-summary", "inline-report"]
    skill: SkillKey
    input_schema_sha256: Digest
    output_schema_sha256: Digest
    agreement_sha256: Digest | None = None

    def digest(self) -> str:
        return sha256(
            b"agent-commons/execution-authority/v1\n" + _canonical(self.model_dump())
        ).hexdigest()


def inline_authority(
    recipient: UUID, skill: str, agreement_sha256: str | None = None
) -> ExecutionAuthority:
    """Derive the resource, purpose and schema from receiver-owned inputs."""
    if skill not in PURPOSES:
        raise ValueError("Skill has no scoped execution policy")
    input_digest, output_digest = schema_digests(skill)
    return ExecutionAuthority(
        action="execute",
        resource=f"inline:{recipient}",
        purpose=PURPOSES[skill],
        skill=skill,
        input_schema_sha256=input_digest,
        output_schema_sha256=output_digest,
        agreement_sha256=agreement_sha256,
    )
