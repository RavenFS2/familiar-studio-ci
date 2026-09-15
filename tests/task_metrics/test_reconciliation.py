"""Stale work can be classified, never blindly replayed."""

from dataclasses import replace

import pytest

from omnigent.entities import Task
from omnigent.task_metrics.reconciliation import RunnerLiveness, build_reconciliation_plan


def task(**changes):
    changes = {"state": "draft", "attempts": 0, "max_attempts": 3, **changes}
    return Task(
        id="a" * 32,
        goal="marker",
        acceptance_kind="artifact",
        acceptance_spec={},
        created_at=1,
        updated_at=1,
        **changes,
    )


@pytest.mark.parametrize("state", ["draft", "ready"])
def test_never_started_unbound_task_can_be_abandoned(state):
    assert (
        build_reconciliation_plan(task(state=state), [], False, RunnerLiveness(), 30000).action
        == "abandon_unstarted"
    )


@pytest.mark.parametrize("evidence", ["binding", "admission", "output"])
def test_launch_or_output_uncertainty_prevents_abandon(evidence):
    t = task(conversation_id="b" * 32) if evidence == "binding" else task()
    decision = build_reconciliation_plan(
        t, [], evidence == "admission", RunnerLiveness(output_observed=evidence == "output"), 30000
    )
    assert decision.action in {"attention_required", "none"}


def test_dead_runner_with_artifact_is_observation_recovery_only():
    t = task(state="running", attempts=1, max_attempts=3)
    decision = build_reconciliation_plan(
        t,
        [],
        False,
        RunnerLiveness(status="dead", reason="runner_exited", runner_id="runner"),
        30000,
    )
    assert decision.action == "record_runner_loss"
    assert decision.after_state == "ready"
    assert (
        build_reconciliation_plan(
            replace(t, acceptance_kind="command"),
            [],
            False,
            RunnerLiveness(status="dead", reason="runner_exited", runner_id="runner"),
            30000,
        ).action
        == "attention_required"
    )


def test_live_and_recent_tasks_are_not_reconciled():
    assert (
        build_reconciliation_plan(
            task(state="running"), [], False, RunnerLiveness(status="live"), 30000
        ).action
        == "none"
    )
    assert build_reconciliation_plan(task(), [], False, RunnerLiveness(), 2).action == "none"


def test_unknown_running_task_requires_attention():
    assert (
        build_reconciliation_plan(
            task(state="running", attempts=1), [], False, RunnerLiveness(), 30000
        ).action
        == "attention_required"
    )
