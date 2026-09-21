"""Pure recovery classification never turns a runner loss into a replay."""

from __future__ import annotations

from dataclasses import replace

from omnigent.entities import Task, TaskAcceptanceCheck
from omnigent.orchestration.task_acceptance import (
    CHECK_NOT_EVALUATED,
    DRAFT,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
)
from omnigent.task_metrics.recovery import build_recovery_queue, classify_recovery


def _task(
    *, state: str = READY, attempts: int = 1, updated_at: int = 100, kind: str = "command"
) -> Task:
    return Task(
        id="task-1",
        goal="Recover the test",
        acceptance_kind=kind,
        acceptance_spec={"command": "pytest -q"},
        state=state,
        attempts=attempts,
        max_attempts=3,
        conversation_id="conversation-1",
        created_at=1,
        updated_at=updated_at,
    )


def _interrupted() -> TaskAcceptanceCheck:
    return TaskAcceptanceCheck(
        id="check-1",
        task_id="task-1",
        seq=1,
        attempt=1,
        kind="command",
        outcome=CHECK_NOT_EVALUATED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail={"interrupted": "runner_exited", "runner_id": "runner-old", "resumable": True},
    )


def test_ready_artifact_runner_loss_with_budget_recommends_a_fresh_check() -> None:
    candidate = classify_recovery(_task(kind="artifact"), [_interrupted()], now=200)

    assert candidate.action == "resume_check"
    assert candidate.reason == "runner_loss:runner_exited"
    assert candidate.interruption == _interrupted().detail


def test_ready_command_runner_loss_requires_attention_without_replay() -> None:
    candidate = classify_recovery(_task(kind="command"), [_interrupted()], now=200)

    assert candidate.action == "attention_required"
    assert candidate.reason == "command_replay_requires_attention"
    assert candidate.interruption == _interrupted().detail


def test_stale_draft_needs_attention_not_a_replay() -> None:
    candidate = classify_recovery(_task(state=DRAFT), [], now=1_000, stalled_after_s=60)

    assert candidate.action == "attention_required"
    assert candidate.reason == "draft_stalled"


def test_active_running_work_is_not_a_recovery_candidate() -> None:
    candidate = classify_recovery(
        _task(state=RUNNING, updated_at=990), [], now=1_000, stalled_after_s=60
    )

    assert candidate.action == "none"


def test_exhausted_runner_loss_requires_attention() -> None:
    candidate = classify_recovery(_task(attempts=3), [_interrupted()], now=200)

    assert candidate.action == "attention_required"
    assert candidate.reason == "runner_loss_requires_attention"


def test_runner_loss_for_a_judge_requires_attention() -> None:
    candidate = classify_recovery(_task(kind="judge"), [_interrupted()], now=200)

    assert candidate.action == "attention_required"
    assert candidate.reason == "runner_loss_requires_attention"


def test_a_newer_check_invalidates_an_old_interruption_recommendation() -> None:
    newer = TaskAcceptanceCheck(
        id="check-2",
        task_id="task-1",
        seq=2,
        attempt=1,
        kind="command",
        outcome="passed",
        provenance="agent_reported",
        detail={},
    )

    candidate = classify_recovery(_task(updated_at=990), [_interrupted(), newer], now=1_000)

    assert candidate.action == "none"


def test_queue_keeps_only_actions_and_prioritizes_safe_checks() -> None:
    stale = _task(state=DRAFT, updated_at=1)
    safe = replace(_task(kind="artifact", updated_at=100), id="safe")
    command = replace(_task(kind="command", updated_at=50), id="command")

    queue = build_recovery_queue(
        [
            (stale, []),
            (safe, [_interrupted()]),
            (command, [_interrupted()]),
            (_task(state=RUNNING, updated_at=990), []),
        ],
        now=1_000,
        stalled_after_s=60,
    )

    assert [(candidate.task.id, candidate.action) for candidate in queue] == [
        ("safe", "resume_check"),
        ("task-1", "attention_required"),
        ("command", "attention_required"),
    ]
