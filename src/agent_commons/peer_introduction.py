"""Portable, voluntary hints for discovering a sovereign peer."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_commons.endpoint_authorization import canonical_endpoint_url

MAX_INTRODUCTION_BYTES = 1024
SovereignRoot = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class PeerIntroduction(BaseModel):
    """An untrusted Card URL and the root a caller intends to resolve."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    version: Literal["1"]
    card_url: Annotated[str, Field(max_length=500)]
    root_fingerprint: SovereignRoot

    @field_validator("card_url")
    @classmethod
    def check_public_card_url(cls, value: str) -> str:
        if "?" in value or canonical_endpoint_url(value) != value:
            raise ValueError("An introduction requires a canonical HTTPS Card URL without a query")
        return value

    @classmethod
    def parse(cls, data: bytes) -> "PeerIntroduction":
        if len(data) > MAX_INTRODUCTION_BYTES:
            raise ValueError("Peer introduction exceeds its byte limit")
        return cls.model_validate_json(data)
