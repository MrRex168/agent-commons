"""Portable proof for a unit of receipt-enabled agreement work."""

from hashlib import sha256
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from agent_commons.authority import Digest
from agent_commons.collaboration import _canonical
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.receipts import ReceiptContext, SignedExecutionReceipt, verify_execution_receipt


def usage_receipt_digest(signed: SignedExecutionReceipt) -> str:
    return sha256(
        b"agent-commons/usage-receipt/v1\n" + _canonical(signed.model_dump(mode="json"))
    ).hexdigest()


class UsageEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    units: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    receipt_sha256: Digest
    signed: SignedExecutionReceipt

    def verify(self, lineage: PortableIdentityLineage, expected: ReceiptContext) -> None:
        """Verify one eligible receipt against independently supplied execution context."""
        payload = self.signed.receipt
        if (
            self.receipt_sha256 != usage_receipt_digest(self.signed)
            or payload.agreement_sha256 is None
            or payload.skill != "analysis.summary@1"
        ):
            raise ValueError("Invalid usage evidence")
        verify_execution_receipt(self.signed, lineage, expected)
