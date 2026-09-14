"""Pure, conservative stale-task decisions; no executor or mutation consumer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from omnigent.entities import Task, TaskAcceptanceCheck


@dataclass(frozen=True, slots=True)
class RunnerLiveness:
    status: Literal["live", "dead", "unknown"] = "unknown"
    runner_id: str | None = None
    reason: str | None = None
    output_observed: bool = False


@dataclass(frozen=True, slots=True)
class ReconciliationDecision:
    action: Literal["abandon_unstarted", "record_runner_loss", "attention_required", "none"]
    reason: str
    after_state: str


def build_reconciliation_plan(
    task: Task,
    checks: Sequence[TaskAcceptanceCheck],
    admission: bool,
    runner_liveness: RunnerLiveness,
    now: int,
) -> ReconciliationDecision:
    """An old timestamp is not proof of death or permission to repeat a command."""

    def decision(action, reason, state=None):
        return ReconciliationDecision(action, reason, state or task.state)

    if task.is_closed:
        return decision("none", "closed")
    if admission or runner_liveness.status == "live":
        return decision("none", "active_admission_or_runner")
    # Attention remains explicit even after recording it updates the task timestamp.
    if (
        checks
        and checks[-1].attempt == task.attempts
        and checks[-1].provenance == "platform_observed"
        and checks[-1].detail.get("reconciliation_action") == "attention_required"
    ):
        return decision("attention_required", "previously_requires_attention")
    if now - task.updated_at < 21600:
        return decision("none", "recent")
    if (
        task.state in {"draft", "ready"}
        and task.attempts == 0
        and task.conversation_id is None
        and not checks
        and not runner_liveness.output_observed
    ):
        return decision("abandon_unstarted", "stale_never_started", "abandoned")
    if (
        task.state == "running"
        and runner_liveness.status == "dead"
        and runner_liveness.runner_id
        and runner_liveness.reason in {"runner_exited", "host_reported_dead"}
        and not runner_liveness.output_observed
        and task.acceptance_kind == "artifact"
    ):
        return decision(
            "record_runner_loss",
            runner_liveness.reason,
            "ready" if task.attempts < task.max_attempts else "failed",
        )
    return decision("attention_required", "ambiguous_execution_no_replay")
