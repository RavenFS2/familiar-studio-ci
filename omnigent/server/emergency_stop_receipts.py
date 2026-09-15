"""Server-owned cleanup evidence; stop labels alone are never evidence."""

from __future__ import annotations

from collections.abc import MutableMapping
from contextvars import ContextVar
from dataclasses import dataclass

Binding = tuple[str | None, str | None]


@dataclass(frozen=True)
class CleanupReceipt:
    binding: Binding
    authority_id: str
    claim: str
    confirmed: bool = True
    boot_witness: str | None = None
    execution_stopped: bool = False


@dataclass
class StopAttempt:
    authority_id: str
    claim: str
    previous_claim: str | None
    receipts: MutableMapping[str, CleanupReceipt]

    def confirmed(self, session_id: str, binding: Binding) -> bool:
        receipt = self.receipts.get(session_id)
        return bool(
            receipt is not None
            and receipt.confirmed
            and receipt.binding == binding
            and receipt.authority_id == self.authority_id
            and receipt.claim in (self.claim, self.previous_claim)
        )

    def record(self, session_id: str, binding: Binding) -> None:
        self.receipts[session_id] = CleanupReceipt(
            binding,
            self.authority_id,
            self.claim,
            True,
            self.get_boot_witness(session_id, binding),
        )

    def execution_stopped(self, session_id: str, binding: Binding) -> bool:
        receipt = self.receipts.get(session_id)
        return bool(
            receipt is not None
            and receipt.confirmed
            and receipt.execution_stopped
            and receipt.binding == binding
            and receipt.authority_id == self.authority_id
            and receipt.claim in (self.claim, self.previous_claim)
        )

    def record_stopped(self, session_id: str, binding: Binding) -> None:
        if not self.confirmed(session_id, binding):
            raise RuntimeError("complete stop requires matching cleanup evidence")
        self.receipts[session_id] = CleanupReceipt(
            binding,
            self.authority_id,
            self.claim,
            True,
            self.get_boot_witness(session_id, binding),
            True,
        )

    def get_boot_witness(self, session_id: str, binding: Binding) -> str | None:
        receipt = self.receipts.get(session_id)
        if (
            receipt is not None
            and receipt.binding == binding
            and receipt.authority_id == self.authority_id
            and receipt.claim in (self.claim, self.previous_claim)
        ):
            return receipt.boot_witness
        return None

    def record_boot_witness(self, session_id: str, binding: Binding, value: str) -> None:
        if not value or len(value) > 512:
            raise ValueError("invalid host boot witness")
        self.receipts[session_id] = CleanupReceipt(
            binding, self.authority_id, self.claim, False, value
        )


current_stop_attempt: ContextVar[StopAttempt | None] = ContextVar(
    "emergency_stop_attempt", default=None
)
