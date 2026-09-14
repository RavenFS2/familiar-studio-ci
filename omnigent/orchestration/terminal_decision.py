"""Pure terminal-decision contracts for scheduled-task runs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass

from omnigent.entities import DeliveryReceipt, ScheduledTask

TRANSPORT_COMPLETION_CONTRACT = "transport.v1"
DELIVERY_RECEIPT_COMPLETION_CONTRACT = "delivery_receipt.v1"
LEGACY_UNVERSIONED_TASK_CONTRACT = "legacy-unversioned.v1"
SUPPORTED_COMPLETION_CONTRACTS = frozenset(
    {TRANSPORT_COMPLETION_CONTRACT, DELIVERY_RECEIPT_COMPLETION_CONTRACT}
)
TASK_CONTRACT_DOMAIN = "familiar-studio.scheduled-task-contract.v1"
TERMINAL_DECISION_DOMAIN = "familiar-studio.terminal-decision.v1"
TRANSPORT_COMPLETED = "completed"
TRANSPORT_FAILED = "failed"
TRANSPORT_UNKNOWN = "unknown"
DECISION_ACCEPTED = "accepted"
DECISION_REJECTED = "rejected"
DECISION_AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class TerminalDecision:
    completion_contract: str
    transport_outcome: str
    decision: str
    reason_codes: tuple[str, ...]
    delivery_receipt_id: str | None
    delivery_request_fingerprint: str | None
    decision_fingerprint: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


def _canonical_json_digest(payload: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()


def validate_completion_contract(value: str) -> str:
    if value not in SUPPORTED_COMPLETION_CONTRACTS:
        raise ValueError(f"unsupported completion contract: {value}")
    return value


def compute_task_contract_version(task: ScheduledTask) -> str:
    return _canonical_json_digest(
        {
            "domain": TASK_CONTRACT_DOMAIN,
            "task_id": task.id,
            "workspace_id": task.workspace_id,
            "user_id": task.user_id,
            "prompt": task.prompt,
            "agent_id": task.agent_id,
            "workspace": task.workspace,
            "host_id": task.host_id,
            "execution_target": task.execution_target,
            "model_override": task.model_override,
            "reasoning_effort": task.reasoning_effort,
            "permission_mode": task.permission_mode,
            "max_cost_usd": task.max_cost_usd,
            "rrule": task.rrule,
            "timezone": task.timezone,
            "base_branch": task.base_branch,
            "completion_contract": task.completion_contract,
        }
    )


def evaluate_terminal_decision(
    *,
    run_id: str,
    scheduled_at: int,
    completion_contract: str,
    task_contract_version: str,
    transport_outcome: str,
    receipts: Sequence[DeliveryReceipt] = (),
    stale: bool = False,
) -> TerminalDecision:
    if transport_outcome not in (
        TRANSPORT_COMPLETED,
        TRANSPORT_FAILED,
        TRANSPORT_UNKNOWN,
    ):
        raise ValueError(f"unsupported transport outcome: {transport_outcome}")
    if stale and transport_outcome != TRANSPORT_UNKNOWN:
        raise ValueError("stale terminal decisions require unknown transport")

    decision = DECISION_ACCEPTED
    reason_codes: tuple[str, ...] = ()
    delivery_receipt_id = None
    delivery_request_fingerprint = None
    if completion_contract not in SUPPORTED_COMPLETION_CONTRACTS:
        decision = DECISION_AMBIGUOUS
        reason_codes = ("COMPLETION_CONTRACT_UNSUPPORTED",)
    elif transport_outcome == TRANSPORT_UNKNOWN:
        decision = DECISION_AMBIGUOUS
        reason_codes = ("TRANSPORT_OUTCOME_UNKNOWN",)
    elif transport_outcome == TRANSPORT_FAILED:
        decision = DECISION_AMBIGUOUS
        reason_codes = ("TRANSPORT_FAILED",)
    elif completion_contract == DELIVERY_RECEIPT_COMPLETION_CONTRACT:
        distinct_receipts = tuple(
            {
                (receipt.id, receipt.request_fingerprint): receipt
                for receipt in receipts
            }.values()
        )
        if not distinct_receipts:
            decision = DECISION_AMBIGUOUS
            reason_codes = ("MISSING_DELIVERY_RECEIPT",)
        elif len(distinct_receipts) == 1:
            receipt = distinct_receipts[0]
            delivery_receipt_id = receipt.id or None
            delivery_request_fingerprint = receipt.request_fingerprint or None
            if (
                not receipt.id
                or not receipt.request_fingerprint
                or (receipt.outcome == "READY_FOR_HUMAN_MERGE" and receipt.reason_codes)
            ):
                decision = DECISION_AMBIGUOUS
                reason_codes = ("MALFORMED_DELIVERY_RECEIPT",)
            elif receipt.outcome == "NOT_READY":
                decision = DECISION_REJECTED
                reason_codes = ("DELIVERY_NOT_READY", *receipt.reason_codes)
            elif receipt.outcome != "READY_FOR_HUMAN_MERGE":
                decision = DECISION_AMBIGUOUS
                reason_codes = ("MALFORMED_DELIVERY_RECEIPT",)
        else:
            decision = DECISION_AMBIGUOUS
            reason_codes = ("MULTIPLE_DELIVERY_RECEIPTS",)

    if stale:
        reason_codes = (*reason_codes, "STALE_RUN")

    decision_payload = {
        "domain": TERMINAL_DECISION_DOMAIN,
        "run_id": run_id,
        "scheduled_at": scheduled_at,
        "completion_contract": completion_contract,
        "task_contract_version": task_contract_version,
        "transport_outcome": transport_outcome,
        "decision": decision,
        "reason_codes": list(reason_codes),
        "delivery_request_fingerprint": delivery_request_fingerprint,
    }
    decision_fingerprint = _canonical_json_digest(decision_payload)

    return TerminalDecision(
        completion_contract=completion_contract,
        transport_outcome=transport_outcome,
        decision=decision,
        reason_codes=reason_codes,
        delivery_receipt_id=delivery_receipt_id,
        delivery_request_fingerprint=delivery_request_fingerprint,
        decision_fingerprint=decision_fingerprint,
    )
