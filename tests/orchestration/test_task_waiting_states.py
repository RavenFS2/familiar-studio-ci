"""A blocked attempt pauses the Task on the same attempt (remediation item 1).

Live incident, 2026-09-15: a worker's final check came back BLOCKED and its
session went idle while the durable Task kept saying ``running``. These
tests pin the new contract: ``running -> waiting_* -> running`` spends no
attempt, a waiting Task may be abandoned but not scored ``failed`` without
resuming, and the blocker classifier only pauses a Task on a named
dependency.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    ACCEPTANCE_COMMAND,
    CHECK_BLOCKED,
    CHECK_NOT_EVALUATED,
    CHECK_OUTCOMES,
    FAILED,
    OPEN_STATES,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    STATES,
    SUCCEEDED,
    TERMINAL_STATES,
    TRANSITION_NOT_ALLOWED,
    WAITING_APPROVAL,
    WAITING_EXTERNAL,
    WAITING_STATES,
    AcceptanceCheckFact,
    TaskTransitionRequest,
    evaluate_task_transition,
)
from omnigent.orchestration.task_blocking import (
    BLOCKER_APPROVAL,
    BLOCKER_EXTERNAL,
    MAX_WAITING_ON_CHARS,
    detect_blocker,
    resume_message,
)

_COMMAND = {"command": "pytest -q", "expected_exit_code": 0}


def _request(current: str, target: str, **overrides: object) -> TaskTransitionRequest:
    fields: dict = {
        "current_state": current,
        "target_state": target,
        "acceptance_kind": ACCEPTANCE_COMMAND,
        "acceptance_spec": _COMMAND,
        "attempts": 1,
        "max_attempts": 1,
    }
    fields.update(overrides)
    return TaskTransitionRequest(**fields)


def test_waiting_states_are_open_and_not_terminal() -> None:
    assert set(WAITING_STATES) == {WAITING_EXTERNAL, WAITING_APPROVAL}
    assert set(WAITING_STATES) <= set(STATES)
    assert set(WAITING_STATES) <= set(OPEN_STATES)
    assert not set(WAITING_STATES) & set(TERMINAL_STATES)
    assert set(OPEN_STATES) | set(TERMINAL_STATES) == set(STATES)
    assert all(len(state) <= 16 for state in STATES), "tasks.state is String(16)"


@pytest.mark.parametrize("waiting", WAITING_STATES)
def test_pause_and_resume_keep_the_attempt(waiting: str) -> None:
    """``running -> waiting -> running`` is a pause, not a retry: the attempt
    counter does not move on either edge, so the budget is intact."""
    paused = evaluate_task_transition(_request(RUNNING, waiting))
    assert paused.allowed and not paused.closes_task
    assert paused.next_attempts == 1

    resumed = evaluate_task_transition(_request(waiting, RUNNING))
    assert resumed.allowed and not resumed.closes_task
    assert resumed.next_attempts == 1


@pytest.mark.parametrize("waiting", WAITING_STATES)
def test_resume_is_allowed_even_with_the_budget_spent(waiting: str) -> None:
    """Resumption must not be gated on the attempt budget: the paused attempt
    already holds its budget, and refusing here would strand the Task."""
    decision = evaluate_task_transition(_request(waiting, RUNNING, attempts=1, max_attempts=1))
    assert decision.allowed


@pytest.mark.parametrize("waiting", WAITING_STATES)
def test_a_waiting_task_may_be_abandoned_but_not_failed_or_succeeded(waiting: str) -> None:
    abandoned = evaluate_task_transition(_request(waiting, ABANDONED, terminal_reason="dropped"))
    assert abandoned.allowed and abandoned.closes_task

    failed = evaluate_task_transition(_request(waiting, FAILED, terminal_reason="gave up"))
    assert TRANSITION_NOT_ALLOWED in failed.reason_codes

    succeeded = evaluate_task_transition(
        _request(
            waiting,
            SUCCEEDED,
            terminal_reason="done",
            latest_passing_check=AcceptanceCheckFact(1, "passed", PROVENANCE_PLATFORM_OBSERVED),
        )
    )
    assert TRANSITION_NOT_ALLOWED in succeeded.reason_codes


@pytest.mark.parametrize("waiting", WAITING_STATES)
def test_only_a_running_attempt_can_pause(waiting: str) -> None:
    for current in (READY, "draft"):
        decision = evaluate_task_transition(_request(current, waiting))
        assert TRANSITION_NOT_ALLOWED in decision.reason_codes, current


def test_blocked_is_a_recorded_check_outcome() -> None:
    assert CHECK_BLOCKED in CHECK_OUTCOMES


def test_platform_withheld_approval_is_an_approval_blocker() -> None:
    """The policy gate holding the acceptance command for a human answer is
    observed by the platform itself, whatever the agent claimed."""
    blocker = detect_blocker(
        claimed_outcome="passed",
        claimed_detail={},
        observation_outcome=CHECK_NOT_EVALUATED,
        observation_detail={"reason": "approval not granted: blast radius"},
    )
    assert blocker is not None
    assert blocker.kind == BLOCKER_APPROVAL
    assert blocker.provenance == PROVENANCE_PLATFORM_OBSERVED
    assert blocker.waiting_state == WAITING_APPROVAL
    assert blocker.as_detail()["waiting_on"].startswith("approval not granted")


def test_agent_may_report_an_external_blocker_when_it_names_the_dependency() -> None:
    blocker = detect_blocker(
        claimed_outcome=CHECK_BLOCKED,
        claimed_detail={"blocker": {"kind": "external", "waiting_on": "  price list from sales "}},
        observation_outcome=CHECK_NOT_EVALUATED,
        observation_detail={"reason": "no OS environment"},
    )
    assert blocker is not None
    assert blocker.kind == BLOCKER_EXTERNAL
    assert blocker.provenance == PROVENANCE_AGENT_REPORTED
    assert blocker.waiting_on == "price list from sales"
    assert blocker.waiting_state == WAITING_EXTERNAL


@pytest.mark.parametrize(
    "claimed_outcome,claimed_detail",
    [
        (CHECK_BLOCKED, {}),
        (CHECK_BLOCKED, {"blocker": "external"}),
        (CHECK_BLOCKED, {"blocker": {"kind": "external"}}),
        (CHECK_BLOCKED, {"blocker": {"kind": "external", "waiting_on": "   "}}),
        (CHECK_BLOCKED, {"blocker": {"kind": "vibes", "waiting_on": "x"}}),
        ("failed", {"blocker": {"kind": "external", "waiting_on": "x"}}),
    ],
)
def test_a_vague_block_claim_does_not_park_the_task(claimed_outcome, claimed_detail) -> None:
    """Without a recognized kind AND a named dependency there is no blocker;
    the check is recorded as whatever the platform observed."""
    assert (
        detect_blocker(
            claimed_outcome=claimed_outcome,
            claimed_detail=claimed_detail,
            observation_outcome="failed",
            observation_detail={"reason": "exit 1, expected 0"},
        )
        is None
    )


def test_waiting_on_is_bounded() -> None:
    blocker = detect_blocker(
        claimed_outcome=CHECK_BLOCKED,
        claimed_detail={"blocker": {"kind": "external", "waiting_on": "x" * 5000}},
        observation_outcome=CHECK_NOT_EVALUATED,
        observation_detail={},
    )
    assert blocker is not None and len(blocker.waiting_on) == MAX_WAITING_ON_CHARS


def test_resume_message_names_the_state_and_the_contract() -> None:
    message = resume_message(BLOCKER_EXTERNAL, 2)
    assert "Attempt 2" in message and WAITING_EXTERNAL in message
    assert "same attempt" in message and "abandoned" in message
