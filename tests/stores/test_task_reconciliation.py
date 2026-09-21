"""Runner recovery cannot overwrite a newer task attempt or runner lease."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlTask, current_workspace_id, workspace_scope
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
    original = tasks._transition_row

    def race(session: Any, row: Any, *args: Any, **kwargs: Any) -> Any:
        task_id = row.id
        monkeypatch.setattr(tasks, "_transition_row", original)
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
        return original(session, row, *args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", race)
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
    original = tasks._transition_row

    def race(session: Any, row: Any, *args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(tasks, "_transition_row", original)
        other.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
        return original(session, row, *args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", race)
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


def _runner_graph(tasks, conversations, monkeypatch, *, child_budget=1, child_runner="runner_old"):
    """Create parent-first IDs so storage order cannot accidentally fix the DAG."""
    parent_conv = conversations.create_conversation(
        runner_id="runner_old", host_id=_HOST, workspace="/work"
    )
    child_conv = conversations.create_conversation(
        runner_id=child_runner, host_id=_HOST, workspace="/work"
    )
    ids = iter(UUID(int=i) for i in range(1, 4))
    with monkeypatch.context() as patch:
        patch.setattr("omnigent.stores.task_store.sqlalchemy_store.uuid.uuid4", lambda: next(ids))
        declared = []
        for conv, budget, parent in (
            (parent_conv.id, 1, None),
            (child_conv.id, child_budget, UUID(int=1).hex),
            (parent_conv.id, 3, None),
        ):
            task = tasks.create(
                goal="Reconcile interrupted graph",
                acceptance_kind="command",
                acceptance_spec={"command": "pytest -q"},
                conversation_id=conv,
                max_attempts=budget,
                parent_task_id=parent,
            )
            tasks.transition(task.id, "ready")
            declared.append(tasks.transition(task.id, "running"))
    return declared


def test_runner_loss_closes_exhausted_graph_child_first_and_reconciles_independent(
    db_uri, conversation_store, monkeypatch
):
    """Parent-first terminalization must not roll back the whole lost runner."""
    tasks = SqlAlchemyTaskStore(db_uri)
    parent, child, independent = _runner_graph(tasks, conversation_store, monkeypatch)
    changed = tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
    assert [t.id for t in changed] == [child.id, parent.id, independent.id]
    assert [tasks.get(t.id).state for t in (parent, child, independent)] == [
        "failed",
        "failed",
        "ready",
    ]
    for task in (parent, child):
        actual = tasks.get(task.id)
        assert actual.terminal_reason == "runner_exited: runner_old"
        assert actual.closed_at is not None
    assert tasks.list_checks(independent.id)[0].detail == {
        "interrupted": "runner_exited",
        "runner_id": "runner_old",
        "attempt": 1,
        "resumable": True,
    }


@pytest.mark.parametrize(
    "child_runner,child_budget,child_state",
    [("runner_old", 3, "ready"), ("runner_external", 1, "running")],
)
def test_runner_loss_parent_waits_for_open_child_without_cascading(
    db_uri, conversation_store, monkeypatch, child_runner, child_budget, child_state
):
    """An open child must yield observed attention, never a false parent verdict."""
    tasks = SqlAlchemyTaskStore(db_uri)
    parent, child, independent = _runner_graph(
        tasks,
        conversation_store,
        monkeypatch,
        child_budget=child_budget,
        child_runner=child_runner,
    )
    changed = tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
    assert {t.id for t in changed} == (
        {parent.id, child.id, independent.id}
        if child_runner == "runner_old"
        else {parent.id, independent.id}
    )
    actual = tasks.get(parent.id)
    assert (actual.state, actual.closed_at, actual.terminal_reason, actual.attempts) == (
        "waiting_external",
        None,
        None,
        1,
    )
    assert tasks.get(child.id).state == child_state
    assert tasks.get(independent.id).state == "ready"
    checks = tasks.list_checks(parent.id)
    assert len(checks) == 1
    assert (checks[0].outcome, checks[0].provenance) == ("not_evaluated", "platform_observed")
    assert checks[0].detail == {
        "interrupted": "runner_exited",
        "runner_id": "runner_old",
        "attempt": 1,
        "resumable": False,
        "blocked_by": "CHILD_TASKS_OPEN",
    }
    if child_runner == "runner_external":
        assert tasks.get(child.id) == child
        assert tasks.list_checks(child.id) == []
    assert tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited") == []
    assert len(tasks.list_checks(parent.id)) == 1


@pytest.mark.parametrize("child_budget", [1, 3])
def test_runner_loss_cycle_waits_without_rolling_back_independent(
    db_uri, conversation_store, monkeypatch, child_budget
):
    """Historical cycles cannot block unrelated recovery or pretend to be runnable."""
    tasks = SqlAlchemyTaskStore(db_uri)
    parent, child, independent = _runner_graph(
        tasks, conversation_store, monkeypatch, child_budget=child_budget
    )
    with tasks._session("seed_corrupt_test_graph") as session:
        session.execute(
            update(SqlTask)
            .where(SqlTask.workspace_id == current_workspace_id(), SqlTask.id == parent.id)
            .values(parent_task_id=child.id)
        )
    other = SqlAlchemyTaskStore(db_uri)
    original = tasks._transition_row

    def observe_committed_peer(session, row, *args, **kwargs):
        if row.id == parent.id:
            # A separate connection must already see the independent commit.
            assert other.get(independent.id).state == "ready"
            assert len(other.list_checks(independent.id)) == 1
        return original(session, row, *args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", observe_committed_peer)
    changed = tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
    assert {t.id for t in changed} == {parent.id, child.id, independent.id}
    assert tasks.get(independent.id).state == "ready"
    assert len(tasks.list_checks(independent.id)) == 1
    for task in (parent, child):
        actual = tasks.get(task.id)
        assert (actual.state, actual.closed_at, actual.attempts) == ("waiting_external", None, 1)
        checks = tasks.list_checks(task.id)
        assert len(checks) == 1
        assert (checks[0].outcome, checks[0].provenance) == ("not_evaluated", "platform_observed")
        assert checks[0].detail == {
            "interrupted": "runner_exited",
            "runner_id": "runner_old",
            "attempt": 1,
            "resumable": False,
            "blocked_by": "CHILD_TASKS_OPEN",
        }


def test_runner_loss_blocked_parent_fallback_preserves_concurrent_rebinding(
    db_uri, conversation_store, monkeypatch
):
    """The waiting fallback must retain the original snapshot's CAS fence."""
    tasks = SqlAlchemyTaskStore(db_uri)
    other = SqlAlchemyTaskStore(db_uri)
    parent, child, independent = _runner_graph(
        tasks, conversation_store, monkeypatch, child_runner="runner_external"
    )
    replacement = conversation_store.create_conversation(runner_id="replacement")
    original = tasks._transition_row

    def rebind_before_transition(session, row, *args, **kwargs):
        if row.id == parent.id:
            monkeypatch.setattr(tasks, "_transition_row", original)
            other.bind_conversation(parent.id, replacement.id)
        return original(session, row, *args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", rebind_before_transition)
    changed = tasks.fail_running_tasks_for_runner("runner_old", reason_code="runner_exited")
    assert [task.id for task in changed] == [independent.id]
    actual = tasks.get(parent.id)
    assert (actual.state, actual.conversation_id, actual.attempts) == (
        "running",
        replacement.id,
        1,
    )
    assert tasks.list_checks(parent.id) == []
    assert tasks.get(child.id) == child
    assert tasks.get(independent.id).state == "ready"


def test_reconciliation_rejects_unproven_death_reason(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)
    with pytest.raises(ValueError):
        tasks.fail_running_tasks_for_runner("runner_old", reason_code="timeout")
    assert tasks.get(task.id).state == "running"


def test_the_host_carrying_a_runners_running_work_is_resolvable(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A dropped runner can be asked about without waiting for its host."""
    tasks = SqlAlchemyTaskStore(db_uri)
    _running(tasks, conversation_store)
    assert tasks.host_id_for_runner("runner_old") == _HOST
    assert tasks.host_id_for_runner("runner_absent") is None


def test_a_runner_with_no_open_attempt_resolves_to_no_host(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Nothing to reconcile means no host worth asking."""
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)
    tasks.transition(task.id, "ready")
    assert tasks.host_id_for_runner("runner_old") is None


class _FakeRegistry:
    """Minimal stand-in for the host and tunnel registries."""

    def __init__(self, entries: dict[str, Any] | None = None) -> None:
        self._entries = entries or {}

    def get(self, key: str) -> Any:
        """
        :param key: Host or runner id.
        :returns: The registered object, or ``None``.
        """
        return self._entries.get(key)


async def _reconcile_disconnected(
    tasks: SqlAlchemyTaskStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    verdict: str | None,
    hosts: dict[str, Any] | None = None,
    tunnels: dict[str, Any] | None = None,
) -> None:
    """Run the disconnect-path reconciliation against a scripted host."""
    from omnigent.server import task_reconciliation

    async def _status(*_args: Any, **_kwargs: Any) -> str | None:
        return verdict

    monkeypatch.setattr(task_reconciliation, "_query_host_runner_status", _status)
    await task_reconciliation.reconcile_disconnected_runner_tasks(
        tasks,
        "runner_old",
        _FakeRegistry({_HOST: object()} if hosts is None else hosts),
        _FakeRegistry(tunnels or {}),
    )


async def test_a_dropped_runner_its_host_calls_gone_reconciles_without_a_reconnect(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 2h43m the task spent falsely "running" on 2026-09-10 closes here."""
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)

    await _reconcile_disconnected(tasks, monkeypatch, verdict="unknown")

    actual = tasks.get(task.id)
    assert actual.state == "ready"
    assert tasks.list_checks(task.id)[0].detail["interrupted"] == "host_reported_unknown"


@pytest.mark.parametrize(
    ("verdict", "hosts", "tunnels"),
    [
        ("alive", None, None),
        (None, None, None),
        ("dead", {}, None),
        ("dead", None, {"runner_old": object()}),
    ],
    ids=["host_says_alive", "no_answer", "host_not_registered", "runner_came_back"],
)
async def test_nothing_short_of_an_authoritative_death_reconciles(
    db_uri: str,
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str | None,
    hosts: dict[str, Any] | None,
    tunnels: dict[str, Any] | None,
) -> None:
    """A dropped tunnel proves nothing; only the host's verdict does."""
    tasks = SqlAlchemyTaskStore(db_uri)
    task = _running(tasks, conversation_store)

    await _reconcile_disconnected(
        tasks, monkeypatch, verdict=verdict, hosts=hosts, tunnels=tunnels
    )

    assert tasks.get(task.id).state == "running"
    assert tasks.list_checks(task.id) == []


def declare(store):
    return store.create(
        goal="fixture",
        acceptance_kind="command",
        acceptance_spec={"command": "echo fixture"},
        now=1,
    )


def test_dry_run_no_write_apply_and_retry_are_durable(db_uri):
    store = SqlAlchemyTaskStore(db_uri)
    task = declare(store)
    planned = store.reconcile_tasks(now=30000)
    assert planned[0]["action"] == "abandon_unstarted"
    assert store.get(task.id).state == "draft"
    assert store.list_checks(task.id) == []
    applied = store.reconcile_tasks(expected=planned, dry_run=False, actor="operator", now=30000)
    assert applied[0]["after_state"] == "abandoned"
    assert store.get(task.id).state == "abandoned"
    assert len(store.list_checks(task.id)) == 1
    reopened = SqlAlchemyTaskStore(db_uri)
    assert (
        reopened.reconcile_tasks(expected=planned, dry_run=False, actor="operator", now=30001)
        == applied
    )
    assert len(reopened.list_checks(task.id)) == 1


def test_changed_timestamp_rolls_back_entire_batch(db_uri):
    store = SqlAlchemyTaskStore(db_uri)
    first, second = declare(store), declare(store)
    planned = store.reconcile_tasks(now=30000)
    store.set_acceptance(
        second.id, acceptance_kind="command", acceptance_spec={"command": "echo changed"}, now=2
    )
    with pytest.raises(TaskRefusal):
        store.reconcile_tasks(expected=planned, dry_run=False, now=30000)
    assert store.get(first.id).state == "draft"
    assert store.list_checks(first.id) == []


def test_observed_output_between_preview_and_apply_refuses(db_uri):
    store = SqlAlchemyTaskStore(db_uri)
    t = declare(store)
    planned = store.reconcile_tasks(now=30000)
    store.record_check(
        t.id, outcome="not_evaluated", provenance="agent_reported", detail={"output": True}
    )
    with pytest.raises(TaskRefusal):
        store.reconcile_tasks(expected=planned, dry_run=False, now=30000)
    assert store.get(t.id).state == "draft"


@pytest.mark.parametrize("live,expected_action", [(True, "none"), (False, "record_runner_loss")])
def test_bound_runner_receipt_and_fresh_heartbeat_are_reconciled(db_uri, live, expected_action):
    from omnigent.db.db_models import SqlConversationMetadata

    store = SqlAlchemyTaskStore(db_uri)
    conversation_id = "b" * 32
    with store._session("fixture_runner") as session:
        session.add(
            SqlConversationMetadata(
                id=conversation_id, runner_id="runner-old", runner_last_seen=29999 if live else 1
            )
        )
    t = store.create(
        goal="fixture",
        acceptance_kind="artifact",
        acceptance_spec={"path": "marker.txt"},
        max_attempts=3,
        conversation_id=conversation_id,
        now=1,
    )
    store.transition(t.id, "ready", now=2)
    store.transition(t.id, "running", now=3)
    store.record_check(
        t.id,
        outcome="not_evaluated",
        provenance="platform_observed",
        detail={"interrupted": "runner_exited", "runner_id": "runner-old"},
        now=4,
    )
    planned = store.reconcile_tasks(now=30000)
    assert planned[0]["action"] == expected_action
    store.reconcile_tasks(expected=planned, dry_run=False, now=30000)
    assert store.get(t.id).state == ("running" if live else "ready")
    if not live:
        assert store.list_checks(t.id)[-1].detail["interrupted"] == "runner_exited"


def test_attention_is_durable_and_does_not_replay(db_uri):
    from omnigent.task_metrics.recovery import classify_recovery

    store = SqlAlchemyTaskStore(db_uri)
    t = declare(store)
    store.transition(t.id, "ready", now=2)
    store.transition(t.id, "running", now=3)
    planned = store.reconcile_tasks(now=30000)
    assert planned[0]["action"] == "attention_required"
    store.reconcile_tasks(expected=planned, dry_run=False, now=30000)
    current = store.get(t.id)
    assert current.state == "running" and current.attempts == 1
    assert (
        classify_recovery(current, store.list_checks(t.id), now=30001).action
        == "attention_required"
    )
