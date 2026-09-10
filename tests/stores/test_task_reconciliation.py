"""Runner recovery cannot overwrite a newer task attempt or runner lease."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.task_store import TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_HOST = "a" * 32


def _running(tasks: SqlAlchemyTaskStore, conversations: SqlAlchemyConversationStore) -> Any:
    conv = conversations.create_conversation(
        runner_id="runner_old", host_id=_HOST, workspace="/work"
    )
    task = tasks.create(
        goal="Complete interrupted work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        max_attempts=3,
        conversation_id=conv.id,
    )
    tasks.transition(task.id, "ready")
    return tasks.transition(task.id, "running")


@pytest.mark.parametrize(
    "winner", ["attempt", "task_rebind", "runner_rebind", "host_rebind", "peer_rebind", "terminal"]
)
def test_runner_recovery_cas_preserves_a_concurrent_winner(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    winner: str,
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    other = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)
    parent_id = task.conversation_id
    if winner == "peer_rebind":
        child = conversation_store.create_conversation(runner_id="runner_old")
        task = tasks.bind_conversation(task.id, child.id)
    original = tasks._latest_passing_row

    def race(session: Any, task_id: str) -> Any:
        monkeypatch.setattr(tasks, "_latest_passing_row", original)
        if winner == "attempt":
            other.transition(task_id, "ready")
            other.transition(task_id, "running")
        elif winner == "task_rebind":
            other.bind_conversation(task_id, conversation_store.create_conversation().id)
        elif winner == "runner_rebind":
            conversation_store.clear_runner_id(task.conversation_id)
            conversation_store.set_runner_id(task.conversation_id, "runner_new")
        elif winner == "host_rebind":
            conversation_store.set_host_id(task.conversation_id, "b" * 32)
        elif winner == "peer_rebind":
            conversation_store.clear_runner_id(parent_id)
            conversation_store.set_runner_id(parent_id, "runner_new")
        else:
            other.transition(task_id, "abandoned", terminal_reason="user stopped")
        return original(session, task_id)

    monkeypatch.setattr(tasks, "_latest_passing_row", race)
    changed = tasks.fail_running_tasks_for_runner(
        "runner_old", reason_code="runner_exited", host_id=_HOST
    )
    assert changed == []
    actual = tasks.get(task.id)
    assert actual.state == ("abandoned" if winner == "terminal" else "running")
    assert actual.attempts == (2 if winner == "attempt" else 1)
    assert actual.terminal_reason == ("user stopped" if winner == "terminal" else None)


def test_late_agent_success_cannot_revive_a_reconciled_task(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    other = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)
    tasks.record_check(task.id, outcome="passed", provenance="agent_reported")
    original = tasks._latest_passing_row

    def race(session: Any, task_id: str) -> Any:
        monkeypatch.setattr(tasks, "_latest_passing_row", original)
        other.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
        return original(session, task_id)

    monkeypatch.setattr(tasks, "_latest_passing_row", race)
    with pytest.raises(TaskRefusal):
        tasks.transition(task.id, "succeeded", terminal_reason="late completion")
    # Budget was 3, so the interrupted attempt went back to ``ready``; a
    # success asserted against the dead attempt cannot land on it either.
    assert tasks.get(task.id).state == "ready"


def test_runner_reconciliation_is_workspace_scoped(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    own = _running(tasks, conversation_store)
    with workspace_scope(17):
        foreign = _running(tasks, conversation_store)
    assert tasks.list_running_runner_ids(_HOST) == ["runner_old"]
    tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
    assert tasks.get(own.id).state == "ready"
    with workspace_scope(17):
        assert tasks.get(foreign.id).state == "running"


def test_runner_loss_with_budget_left_returns_the_task_to_ready(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A lost runner is an interruption, not a verdict, while attempts remain."""
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)  # max_attempts=3, attempts=1

    changed = tasks.fail_running_tasks_for_runner(
        "runner_old", reason_code="host_reported_unknown", host_id=_HOST
    )

    assert [t.id for t in changed] == [task.id]
    actual = tasks.get(task.id)
    assert actual.state == "ready"
    assert actual.attempts == 1
    assert actual.terminal_reason is None
    assert actual.closed_at is None
    # The interruption is evidence in the check log, not a server-log-only fact.
    checks = tasks.list_checks(task.id)
    assert len(checks) == 1
    assert checks[0].outcome == "not_evaluated"
    assert checks[0].provenance == "platform_observed"
    assert checks[0].detail == {
        "interrupted": "host_reported_unknown",
        "runner_id": "runner_old",
        "attempt": 1,
        "resumable": True,
    }
    # And the resume path the kernel already had: start the next attempt.
    resumed = tasks.transition(task.id, "running")
    assert resumed.attempts == 2


def test_runner_loss_with_no_budget_left_closes_the_task_failed(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The one-attempt default still fails on runner loss — with the cause recorded."""
    tasks = SqlAlchemyTaskStore(db_uri)
    conv = conversation_store.create_conversation(
        runner_id="runner_old", host_id=_HOST, workspace="/work"
    )
    task = tasks.create(
        goal="Single-shot work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        max_attempts=1,
        conversation_id=conv.id,
    )
    tasks.transition(task.id, "ready")
    tasks.transition(task.id, "running")

    changed = tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")

    assert [t.id for t in changed] == [task.id]
    actual = tasks.get(task.id)
    assert actual.state == "failed"
    assert actual.terminal_reason == "runner_exited: runner_old"
    # A closed task refuses further checks, so the interruption record is
    # skipped here; the terminal reason already carries the cause.
    assert tasks.list_checks(task.id) == []


def test_reconciliation_rejects_unproven_death_reason(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)
    with pytest.raises(ValueError):
        tasks.fail_running_tasks_for_runner("runner_old", reason_code="timeout")
    assert tasks.get(task.id).state == "running"
