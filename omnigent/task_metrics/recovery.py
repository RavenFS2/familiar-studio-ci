"""Classify open work for a human or orchestrator recovery queue.

The classifier is intentionally pure and conservative.  It never starts a
runner and it never repeats a task: the only automatic-looking action it can
recommend is ``resume_check``, whose consumer must perform a fresh acceptance
observation before it changes task state.  This keeps a runner loss separate
from a reason to replay side effects.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.entities import Task, TaskAcceptanceCheck
from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_COMMAND,
    CHECK_NOT_EVALUATED,
    DRAFT,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
)
from omnigent.task_metrics.report import DEFAULT_STALLED_AFTER_S, RUNNER_LOSS_REASON_PREFIXES

RecoveryAction = Literal["resume_check", "attention_required", "none"]


@dataclass(frozen=True, slots=True)
class RecoveryCandidate:
    """One open task and the safest next action the facts support.

    :param task: The durable task; this module never mutates it.
    :param reason: A stable explanation for queue consumers.
    :param action: ``resume_check`` only for artifact acceptance after an
        authoritative runner-loss receipt; ``attention_required`` when replay
        would be unsafe; ``none`` when recovery is not currently indicated.
    :param interruption: The latest authoritative interruption detail, if
        present.  It preserves the reason and original runner for a reader.
    """

    task: Task
    reason: str
    action: RecoveryAction
    interruption: Mapping[str, Any] | None = None


def _latest_runner_interruption(
    checks: Sequence[TaskAcceptanceCheck],
) -> TaskAcceptanceCheck | None:
    """Return the current interruption receipt, never an older one."""
    if checks:
        check = checks[-1]
        interrupted = check.detail.get("interrupted")
        if (
            check.outcome == CHECK_NOT_EVALUATED
            and check.provenance == PROVENANCE_PLATFORM_OBSERVED
            and isinstance(interrupted, str)
            and interrupted in RUNNER_LOSS_REASON_PREFIXES
        ):
            return check
    return None


def classify_recovery(
    task: Task,
    checks: Sequence[TaskAcceptanceCheck],
    *,
    now: int | None = None,
    stalled_after_s: int = DEFAULT_STALLED_AFTER_S,
) -> RecoveryCandidate:
    """Classify one task without performing a lifecycle transition.

    A ``ready`` artifact task with budget after an authoritative runner-loss
    receipt is safe to *check* again, not safe to blindly replay. Other stale
    or ambiguous open work is surfaced as attention-required.
    """
    now = int(time.time()) if now is None else now
    interruption = _latest_runner_interruption(checks)
    if task.is_closed:
        return RecoveryCandidate(task, "closed", "none")
    if (
        checks
        and checks[-1].attempt == task.attempts
        and checks[-1].provenance == "platform_observed"
        and checks[-1].detail.get("reconciliation_action") == "attention_required"
    ):
        return RecoveryCandidate(task, "reconciliation_requires_attention", "attention_required")
    if interruption is not None and task.state == READY and task.attempts < task.max_attempts:
        if task.acceptance_kind == ACCEPTANCE_ARTIFACT:
            return RecoveryCandidate(
                task,
                f"runner_loss:{interruption.detail['interrupted']}",
                "resume_check",
                dict(interruption.detail),
            )
        if task.acceptance_kind == ACCEPTANCE_COMMAND:
            return RecoveryCandidate(
                task,
                "command_replay_requires_attention",
                "attention_required",
                dict(interruption.detail),
            )
    if interruption is not None:
        return RecoveryCandidate(
            task,
            "runner_loss_requires_attention",
            "attention_required",
            dict(interruption.detail),
        )

    idle_s = max(0, now - task.updated_at)
    if task.state == DRAFT and idle_s >= stalled_after_s:
        return RecoveryCandidate(task, "draft_stalled", "attention_required")
    if task.state == READY and idle_s >= stalled_after_s:
        return RecoveryCandidate(task, "ready_stalled", "attention_required")
    if task.state == RUNNING and idle_s >= stalled_after_s:
        return RecoveryCandidate(task, "running_stalled", "attention_required")
    return RecoveryCandidate(task, "not_recovery_candidate", "none")


def build_recovery_queue(
    task_checks: Sequence[tuple[Task, Sequence[TaskAcceptanceCheck]]],
    *,
    now: int | None = None,
    stalled_after_s: int = DEFAULT_STALLED_AFTER_S,
) -> list[RecoveryCandidate]:
    """Return actionable open candidates, deterministically oldest first."""
    candidates = [
        classify_recovery(task, checks, now=now, stalled_after_s=stalled_after_s)
        for task, checks in task_checks
    ]
    actionable = [candidate for candidate in candidates if candidate.action != "none"]
    return sorted(
        actionable,
        key=lambda candidate: (
            candidate.action != "resume_check",
            candidate.task.updated_at,
            candidate.task.id,
        ),
    )
