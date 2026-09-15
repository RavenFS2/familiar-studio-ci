import dataclasses
from collections.abc import Iterator, Sequence

import pytest

from omnigent.entities import DeliveryReceipt, ScheduledTask, ScheduledTaskRun
from omnigent.orchestration.artifact_bound_delivery_gate import ArtifactRef, EvidenceRef
from omnigent.orchestration.terminal_decision import (
    compute_task_contract_version,
    evaluate_terminal_decision,
)


def _receipt(
    *,
    outcome: str,
    reason_codes: tuple[str, ...] = (),
    receipt_id: str = "receipt-1",
    request_fingerprint: str = "request-1",
) -> DeliveryReceipt:
    return DeliveryReceipt(
        id=receipt_id,
        parent_conversation_id="parent-1",
        implementer_conversation_id="implementer-1",
        reviewer_conversation_id="reviewer-1",
        implementer_agent="implementer",
        reviewer_agent="reviewer",
        implementer_model="gpt-5",
        reviewer_model="claude-opus",
        implementer_provider="openai",
        reviewer_provider="claude",
        outcome=outcome,
        reason_codes=reason_codes,
        candidate_digest="a" * 64,
        reviewed_candidate_digest="a" * 64,
        reviewed_target_digest="b" * 64,
        current_target_digest="b" * 64,
        verdict="APPROVE",
        artifacts=(ArtifactRef(path="result.txt", sha256="c" * 64, size_bytes=1),),
        self_check_evidence=EvidenceRef(
            kind="self_check",
            reference="self-check-1",
            succeeded=True,
        ),
        review_evidence=EvidenceRef(
            kind="review",
            reference="review-1",
            succeeded=True,
        ),
        pre_tree_digest="d" * 64,
        post_tree_digest="d" * 64,
        request_fingerprint=request_fingerprint,
        created_at=1,
    )


class _ExplodingReceipts(Sequence[DeliveryReceipt]):
    def __getitem__(self, index: int) -> DeliveryReceipt:
        raise AssertionError("receipts were indexed")

    def __len__(self) -> int:
        raise AssertionError("receipts were sized")

    def __iter__(self) -> Iterator[DeliveryReceipt]:
        raise AssertionError("receipts were iterated")


def _terminal_fingerprint(
    *,
    run_id: str = "run-1",
    scheduled_at: int = 10,
    completion_contract: str = "transport.v1",
    task_contract_version: str = "a" * 64,
    transport_outcome: str = "completed",
    receipts: tuple[DeliveryReceipt, ...] = (),
    stale: bool = False,
) -> str:
    return evaluate_terminal_decision(
        run_id=run_id,
        scheduled_at=scheduled_at,
        completion_contract=completion_contract,
        task_contract_version=task_contract_version,
        transport_outcome=transport_outcome,
        receipts=receipts,
        stale=stale,
    ).decision_fingerprint


def _task_values() -> dict[str, object]:
    return {
        "id": "task-1",
        "workspace_id": 7,
        "name": "nightly",
        "prompt": "ship",
        "rrule": "FREQ=DAILY",
        "user_id": "user-1",
        "agent_id": "agent-1",
        "timezone": "UTC",
        "created_at": 1,
        "model_override": "gpt-5",
        "reasoning_effort": "high",
        "permission_mode": "acceptEdits",
        "max_cost_usd": 12.5,
        "workspace": "C:\\workspace",
        "base_branch": "main",
        "execution_target": "connected_host",
        "host_id": "host-1",
        "state": "active",
        "last_run_at": 2,
        "last_run_conversation_id": "conversation-1",
        "updated_at": 3,
        "completion_contract": "transport.v1",
    }


def _task(**overrides: object) -> ScheduledTask:
    values = _task_values()
    values.update(overrides)
    return ScheduledTask(**values)  # type: ignore[arg-type]


def test_scheduled_task_defaults_to_transport_completion_contract() -> None:
    task = ScheduledTask(
        id="task-1",
        name="nightly",
        prompt="ship",
        rrule="FREQ=DAILY",
        user_id="user-1",
        agent_id="agent-1",
        timezone="UTC",
        created_at=1,
    )
    assert task.completion_contract == "transport.v1"


def test_scheduled_task_run_defaults_terminal_decision_fields() -> None:
    run = ScheduledTaskRun(
        id="run-1",
        scheduled_task_id="task-1",
        status="running",
        scheduled_at=10,
    )

    assert run.completion_contract == "transport.v1"
    assert run.task_contract_version is None
    assert run.transport_outcome is None
    assert run.transport_error is None
    assert run.transport_error_code is None
    assert run.task_decision is None
    assert run.decision_reason_codes is None
    assert run.delivery_receipt_id is None
    assert run.delivery_request_fingerprint is None
    assert run.decision_fingerprint is None


def test_scheduled_task_run_normalizes_decision_reasons_to_tuple() -> None:
    run = ScheduledTaskRun(
        id="run-1",
        scheduled_task_id="task-1",
        status="running",
        scheduled_at=10,
        decision_reason_codes=["FIRST", "SECOND"],  # type: ignore[arg-type]
    )

    assert run.decision_reason_codes == ("FIRST", "SECOND")
    assert isinstance(run.decision_reason_codes, tuple)


def test_scheduled_task_run_distinguishes_null_from_empty_reason_list() -> None:
    historical = ScheduledTaskRun(
        id="run-historical",
        scheduled_task_id="task-1",
        status="running",
        scheduled_at=10,
    )
    proven_empty = ScheduledTaskRun(
        id="run-proven-empty",
        scheduled_task_id="task-1",
        status="running",
        scheduled_at=10,
        decision_reason_codes=[],  # type: ignore[arg-type]
    )

    assert historical.decision_reason_codes is None
    assert proven_empty.decision_reason_codes == ()
    assert isinstance(proven_empty.decision_reason_codes, tuple)


@pytest.mark.parametrize(
    ("receipt_outcome", "receipt_reason_codes"),
    [
        pytest.param("READY_FOR_HUMAN_MERGE", (), id="ready"),
        pytest.param("NOT_READY", ("TARGET_DRIFT",), id="not-ready"),
    ],
)
def test_transport_completed_is_accepted_without_receipt_binding(
    receipt_outcome: str,
    receipt_reason_codes: tuple[str, ...],
) -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="transport.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(
                outcome=receipt_outcome,
                reason_codes=receipt_reason_codes,
            ),
        ),
    )

    assert decision.decision == "accepted"
    assert decision.reason_codes == ()
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_transport_failed_is_ambiguous() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="transport.v1",
        task_contract_version="a" * 64,
        transport_outcome="failed",
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("TRANSPORT_FAILED",)


@pytest.mark.parametrize(
    "completion_contract",
    ["transport.v1", "delivery_receipt.v1"],
)
def test_unknown_transport_is_ambiguous_for_supported_contract(
    completion_contract: str,
) -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract=completion_contract,
        task_contract_version="a" * 64,
        transport_outcome="unknown",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("TRANSPORT_OUTCOME_UNKNOWN",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


@pytest.mark.parametrize(
    ("completion_contract", "receipts"),
    [
        pytest.param("transport.v1", (), id="transport"),
        pytest.param(
            "delivery_receipt.v1",
            (_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
            id="delivery-with-ready-receipt",
        ),
    ],
)
def test_out_of_domain_transport_outcome_is_rejected(
    completion_contract: str,
    receipts: tuple[DeliveryReceipt, ...],
) -> None:
    with pytest.raises(ValueError, match="unsupported transport outcome"):
        evaluate_terminal_decision(
            run_id="run-1",
            scheduled_at=10,
            completion_contract=completion_contract,
            task_contract_version="a" * 64,
            transport_outcome="cancelled",
            receipts=receipts,
        )


@pytest.mark.parametrize(
    (
        "completion_contract",
        "transport_outcome",
        "expected_decision",
        "expected_reason_codes",
    ),
    [
        pytest.param(
            "future.v2",
            "completed",
            "ambiguous",
            ("COMPLETION_CONTRACT_UNSUPPORTED",),
            id="unsupported-contract",
        ),
        pytest.param(
            "delivery_receipt.v1",
            "unknown",
            "ambiguous",
            ("TRANSPORT_OUTCOME_UNKNOWN",),
            id="unknown-transport",
        ),
        pytest.param(
            "delivery_receipt.v1",
            "failed",
            "ambiguous",
            ("TRANSPORT_FAILED",),
            id="failed-transport",
        ),
        pytest.param(
            "transport.v1",
            "completed",
            "accepted",
            (),
            id="completed-transport-contract",
        ),
        pytest.param(
            "transport.v1",
            "cancelled",
            None,
            None,
            id="out-of-domain-transport",
        ),
    ],
)
def test_receipt_ignored_paths_do_not_materialize_receipts(
    completion_contract: str,
    transport_outcome: str,
    expected_decision: str | None,
    expected_reason_codes: tuple[str, ...] | None,
) -> None:
    receipts = _ExplodingReceipts()
    if expected_decision is None:
        with pytest.raises(ValueError, match="unsupported transport outcome"):
            evaluate_terminal_decision(
                run_id="run-1",
                scheduled_at=10,
                completion_contract=completion_contract,
                task_contract_version="a" * 64,
                transport_outcome=transport_outcome,
                receipts=receipts,
            )
        return

    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract=completion_contract,
        task_contract_version="a" * 64,
        transport_outcome=transport_outcome,
        receipts=receipts,
    )

    assert decision.decision == expected_decision
    assert decision.reason_codes == expected_reason_codes
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_single_ready_receipt_is_accepted_and_bound() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )

    assert decision.decision == "accepted"
    assert decision.reason_codes == ()
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_not_ready_receipt_is_rejected_with_ordered_reasons() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(
                outcome="NOT_READY",
                reason_codes=("TARGET_DRIFT", "REVIEW_NOT_APPROVED"),
            ),
        ),
    )

    assert decision.decision == "rejected"
    assert decision.reason_codes == (
        "DELIVERY_NOT_READY",
        "TARGET_DRIFT",
        "REVIEW_NOT_APPROVED",
    )
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_not_ready_receipt_with_empty_reasons_is_rejected() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(_receipt(outcome="NOT_READY", reason_codes=()),),
    )

    assert decision.decision == "rejected"
    assert decision.reason_codes == ("DELIVERY_NOT_READY",)
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_missing_delivery_receipt_is_ambiguous_and_unbound() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MISSING_DELIVERY_RECEIPT",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_multiple_distinct_receipts_are_ambiguous_and_unbound() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(outcome="READY_FOR_HUMAN_MERGE"),
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                receipt_id="receipt-2",
                request_fingerprint="request-2",
            ),
        ),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MULTIPLE_DELIVERY_RECEIPTS",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


@pytest.mark.parametrize(
    ("second_receipt_id", "second_request_fingerprint"),
    [
        pytest.param("receipt-1", "request-2", id="same-id"),
        pytest.param("receipt-2", "request-1", id="same-fingerprint"),
    ],
)
def test_receipts_are_distinct_when_either_identity_component_differs(
    second_receipt_id: str,
    second_request_fingerprint: str,
) -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(outcome="READY_FOR_HUMAN_MERGE"),
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                receipt_id=second_receipt_id,
                request_fingerprint=second_request_fingerprint,
            ),
        ),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MULTIPLE_DELIVERY_RECEIPTS",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_exact_duplicate_receipt_counts_once() -> None:
    receipt = _receipt(outcome="READY_FOR_HUMAN_MERGE")

    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(receipt, receipt),
    )

    assert decision.decision == "accepted"
    assert decision.reason_codes == ()
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_ready_receipt_with_reasons_is_malformed_but_bound_for_audit() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                reason_codes=("CONTRADICTORY_REASON",),
            ),
        ),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MALFORMED_DELIVERY_RECEIPT",)
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_receipt_without_id_is_malformed_and_preserves_fingerprint() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                receipt_id="",
            ),
        ),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MALFORMED_DELIVERY_RECEIPT",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint == "request-1"


def test_receipt_without_fingerprint_is_malformed_and_preserves_id() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                request_fingerprint="",
            ),
        ),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MALFORMED_DELIVERY_RECEIPT",)
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint is None


def test_unknown_receipt_outcome_is_malformed_and_bound_for_audit() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
        receipts=(_receipt(outcome="MAYBE_READY"),),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MALFORMED_DELIVERY_RECEIPT",)
    assert decision.delivery_receipt_id == "receipt-1"
    assert decision.delivery_request_fingerprint == "request-1"


def test_unsupported_completion_contract_fails_closed_before_transport() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="future.v2",
        task_contract_version="a" * 64,
        transport_outcome="unknown",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("COMPLETION_CONTRACT_UNSUPPORTED",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_stale_unknown_transport_appends_stale_reason() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="transport.v1",
        task_contract_version="a" * 64,
        transport_outcome="unknown",
        stale=True,
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("TRANSPORT_OUTCOME_UNKNOWN", "STALE_RUN")


def test_stale_decision_requires_unknown_transport() -> None:
    with pytest.raises(ValueError, match=r"stale.*unknown"):
        evaluate_terminal_decision(
            run_id="run-1",
            scheduled_at=10,
            completion_contract="transport.v1",
            task_contract_version="a" * 64,
            transport_outcome="completed",
            stale=True,
        )


def test_failed_transport_ignores_ready_receipt() -> None:
    decision = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
        transport_outcome="failed",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )

    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("TRANSPORT_FAILED",)
    assert decision.delivery_receipt_id is None
    assert decision.delivery_request_fingerprint is None


def test_completion_contract_validation_uses_closed_supported_set() -> None:
    from omnigent.orchestration.terminal_decision import validate_completion_contract

    assert validate_completion_contract("transport.v1") == "transport.v1"
    assert validate_completion_contract("delivery_receipt.v1") == "delivery_receipt.v1"
    with pytest.raises(ValueError, match="unsupported completion contract"):
        validate_completion_contract("future.v2")


def test_terminal_decision_is_frozen_and_normalizes_reason_codes() -> None:
    from omnigent.orchestration.terminal_decision import TerminalDecision

    decision = TerminalDecision(
        completion_contract="transport.v1",
        transport_outcome="failed",
        decision="ambiguous",
        reason_codes=["TRANSPORT_FAILED"],  # type: ignore[arg-type]
        delivery_receipt_id=None,
        delivery_request_fingerprint=None,
        decision_fingerprint="a" * 64,
    )

    assert decision.reason_codes == ("TRANSPORT_FAILED",)
    assert isinstance(decision.reason_codes, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.decision = "accepted"  # type: ignore[misc]


def test_terminal_decision_normalizes_empty_reason_list_to_tuple() -> None:
    from omnigent.orchestration.terminal_decision import TerminalDecision

    decision = TerminalDecision(
        completion_contract="transport.v1",
        transport_outcome="completed",
        decision="accepted",
        reason_codes=[],  # type: ignore[arg-type]
        delivery_receipt_id=None,
        delivery_request_fingerprint=None,
        decision_fingerprint="a" * 64,
    )

    assert decision.reason_codes == ()
    assert isinstance(decision.reason_codes, tuple)


def test_equal_terminal_inputs_have_same_lowercase_sha256_fingerprint() -> None:
    first = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="transport.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
    )
    second = evaluate_terminal_decision(
        run_id="run-1",
        scheduled_at=10,
        completion_contract="transport.v1",
        task_contract_version="a" * 64,
        transport_outcome="completed",
    )

    assert first.decision_fingerprint == second.decision_fingerprint
    assert len(first.decision_fingerprint) == 64
    assert set(first.decision_fingerprint) <= set("0123456789abcdef")


def test_terminal_fingerprint_changes_with_run_id() -> None:
    assert _terminal_fingerprint() != _terminal_fingerprint(run_id="run-2")


def test_terminal_fingerprint_changes_with_scheduled_at() -> None:
    assert _terminal_fingerprint() != _terminal_fingerprint(scheduled_at=11)


def test_terminal_fingerprint_changes_with_completion_contract() -> None:
    transport = _terminal_fingerprint(transport_outcome="unknown")
    delivery = _terminal_fingerprint(
        completion_contract="delivery_receipt.v1",
        transport_outcome="unknown",
    )

    assert transport != delivery


def test_terminal_fingerprint_changes_with_task_contract_version() -> None:
    assert _terminal_fingerprint() != _terminal_fingerprint(task_contract_version="b" * 64)


def test_terminal_fingerprint_changes_with_transport_outcome() -> None:
    completed = _terminal_fingerprint(
        completion_contract="future.v2",
        transport_outcome="completed",
    )
    failed = _terminal_fingerprint(
        completion_contract="future.v2",
        transport_outcome="failed",
    )

    assert completed != failed


def test_terminal_fingerprint_changes_with_decision_reasons() -> None:
    base = _terminal_fingerprint(transport_outcome="unknown")
    stale = _terminal_fingerprint(transport_outcome="unknown", stale=True)

    assert base != stale


def test_terminal_fingerprint_changes_with_selected_request_fingerprint() -> None:
    first = _terminal_fingerprint(
        completion_contract="delivery_receipt.v1",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )
    second = _terminal_fingerprint(
        completion_contract="delivery_receipt.v1",
        receipts=(
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                request_fingerprint="request-2",
            ),
        ),
    )

    assert first != second


def test_terminal_fingerprint_matches_exact_canonical_payload() -> None:
    assert (
        _terminal_fingerprint()
        == "d9f70893a1521a7ddd26b9a96aa8b8aebcfef47473c863cf16560010e993ed57"
    )


def test_terminal_fingerprint_matches_non_ascii_canonical_utf8_payload() -> None:
    assert (
        _terminal_fingerprint(run_id="запуск-1-🚀")
        == "e29522283789f94260db0127337a87e7e77fb3414d7e0932d6888e8187f808a8"
    )


def test_terminal_fingerprint_excludes_receipt_id() -> None:
    first = _terminal_fingerprint(
        completion_contract="delivery_receipt.v1",
        receipts=(_receipt(outcome="READY_FOR_HUMAN_MERGE"),),
    )
    second = _terminal_fingerprint(
        completion_contract="delivery_receipt.v1",
        receipts=(
            _receipt(
                outcome="READY_FOR_HUMAN_MERGE",
                receipt_id="receipt-2",
            ),
        ),
    )

    assert first == second


def test_task_contract_digest_is_order_independent_lowercase_sha256() -> None:
    forward = _task_values()
    reverse = dict(reversed(tuple(forward.items())))
    first = compute_task_contract_version(ScheduledTask(**forward))  # type: ignore[arg-type]
    second = compute_task_contract_version(ScheduledTask(**reverse))  # type: ignore[arg-type]

    assert first == second
    assert len(first) == 64
    assert set(first) <= set("0123456789abcdef")


def test_task_contract_digest_matches_exact_canonical_payload() -> None:
    assert (
        compute_task_contract_version(_task())
        == "2cdad57b9e808472dc7df705ea52bb67427b8ef5139dcec3865fa332334b589f"
    )


def test_task_contract_digest_matches_non_ascii_canonical_utf8_payload() -> None:
    assert (
        compute_task_contract_version(_task(prompt="Доставь café 🚀"))
        == "c9a800c53ccc3b29fcb4734bb64a39cf8cf58d8b74464745d49277ec9089ccc9"
    )


@pytest.mark.parametrize(
    ("field", "changed_value"),
    [
        ("id", "task-2"),
        ("workspace_id", 8),
        ("user_id", "user-2"),
        ("prompt", "review"),
        ("agent_id", "agent-2"),
        ("workspace", "D:\\workspace"),
        ("host_id", "host-2"),
        ("execution_target", "remote_host"),
        ("model_override", "claude-opus"),
        ("reasoning_effort", "medium"),
        ("permission_mode", "bypassPermissions"),
        ("max_cost_usd", 99.5),
        ("rrule", "FREQ=WEEKLY"),
        ("timezone", "Europe/Kyiv"),
        ("base_branch", "release"),
        ("completion_contract", "delivery_receipt.v1"),
    ],
)
def test_task_contract_digest_changes_with_execution_input(
    field: str,
    changed_value: object,
) -> None:
    assert compute_task_contract_version(_task()) != compute_task_contract_version(
        _task(**{field: changed_value})
    )


@pytest.mark.parametrize(
    ("field", "changed_value"),
    [
        ("name", "renamed"),
        ("state", "paused"),
        ("created_at", 100),
        ("updated_at", 101),
        ("last_run_at", 102),
        ("last_run_conversation_id", "conversation-2"),
    ],
)
def test_task_contract_digest_excludes_display_and_bookkeeping_fields(
    field: str,
    changed_value: object,
) -> None:
    assert compute_task_contract_version(_task()) == compute_task_contract_version(
        _task(**{field: changed_value})
    )
