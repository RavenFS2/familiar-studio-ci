"""Confirmed session stops abandon only work still carried by that lease."""

from uuid import UUID

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlTask, current_workspace_id
from omnigent.stores.task_store import TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore


@pytest.fixture
def tasks(db_uri):
    return SqlAlchemyTaskStore(db_uri)


def declare(tasks, session_id, state="running", *, parent_task_id=None):
    task = tasks.create(
        goal="Finish project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=session_id,
        parent_task_id=parent_task_id,
        max_attempts=3,
    )
    if state == "draft":
        return task
    tasks.transition(task.id, "ready")
    if state == "ready":
        return tasks.get(task.id)
    tasks.transition(task.id, "running")
    if state == "succeeded":
        tasks.record_check(task.id, outcome="passed", provenance="platform_observed")
    if state != "running":
        tasks.transition(task.id, state, terminal_reason="existing verdict")
    return tasks.get(task.id)


def test_stop_closes_parent_first_selected_tree_child_first(
    tasks, conversation_store, monkeypatch
):
    stopped = conversation_store.create_conversation(runner_id="runner")
    # Both task indexes visit this parent before its descendants.
    ids = iter(UUID(int=i) for i in range(1, 5))
    with monkeypatch.context() as patch:
        patch.setattr("omnigent.stores.task_store.sqlalchemy_store.uuid.uuid4", lambda: next(ids))
        parent = declare(tasks, stopped.id)
        child = declare(tasks, stopped.id, parent_task_id=parent.id)
        grandchild = declare(tasks, stopped.id, parent_task_id=child.id)
        sibling = declare(tasks, stopped.id, parent_task_id=parent.id)
    before = [parent, child, grandchild, sibling]
    try:
        changed = tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    except TaskRefusal as error:
        assert error.reason_codes == ("CHILD_TASKS_OPEN",)
        assert [tasks.get(task.id) for task in before] == before
        raise
    assert [task.id for task in changed] == [grandchild.id, child.id, sibling.id, parent.id]
    for task in changed:
        assert tasks.get(task.id) == task
        assert task.state == "abandoned"
        assert task.terminal_reason == "emergency_stop"
        assert task.closed_at is not None
        assert task.attempts == 1
    assert tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner") == []


@pytest.mark.parametrize("waiting", ["waiting_approval", "waiting_external"])
def test_stop_closes_waiting_descendant(tasks, conversation_store, waiting):
    stopped = conversation_store.create_conversation(runner_id="runner")
    parent = declare(tasks, stopped.id)
    child = declare(tasks, stopped.id, waiting, parent_task_id=parent.id)
    changed = tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert [task.id for task in changed] == [child.id, parent.id]
    assert all(
        task.state == "abandoned" and task.terminal_reason == "emergency_stop" for task in changed
    )


def test_stop_external_open_child_rolls_back_selected_descendants(tasks, conversation_store):
    stopped = conversation_store.create_conversation(runner_id="runner")
    neighbor = conversation_store.create_conversation(runner_id="runner")
    parent = declare(tasks, stopped.id)
    child = declare(tasks, stopped.id, parent_task_id=parent.id)
    external = declare(tasks, neighbor.id, parent_task_id=parent.id)
    before = [parent, child, external]
    with pytest.raises(TaskRefusal) as refused:
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert refused.value.reason_codes == ("CHILD_TASKS_OPEN",)
    assert [tasks.get(task.id) for task in before] == before


@pytest.mark.parametrize("self_cycle", [False, True])
def test_stop_unresolved_selected_graph_rolls_back(tasks, conversation_store, self_cycle):
    stopped = conversation_store.create_conversation(runner_id="runner")
    parent = declare(tasks, stopped.id)
    child = declare(tasks, stopped.id, parent_task_id=parent.id)
    independent = declare(tasks, stopped.id)
    # Corrupt historical data cannot be produced through normal admission.
    with tasks._session("seed_corrupt_test_graph") as session:
        session.execute(
            update(SqlTask)
            .where(SqlTask.workspace_id == current_workspace_id(), SqlTask.id == parent.id)
            .values(parent_task_id=parent.id if self_cycle else child.id)
        )
    before = [tasks.get(task.id) for task in (parent, child, independent)]
    with pytest.raises(TaskRefusal) as refused:
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert refused.value.reason_codes == ("CHILD_TASKS_OPEN",)
    assert [tasks.get(task.id) for task in before] == before


@pytest.mark.parametrize("same_session", [False, True])
def test_stop_concurrent_child_outside_snapshot_rolls_back(
    tasks, conversation_store, db_uri, monkeypatch, same_session
):
    stopped = conversation_store.create_conversation(runner_id="runner")
    neighbor = conversation_store.create_conversation(runner_id="runner")
    parent = declare(tasks, stopped.id)
    child = declare(tasks, stopped.id, parent_task_id=parent.id)
    concurrent = SqlAlchemyTaskStore(db_uri)
    original = tasks._transition_row
    admitted = []

    def admit_before_first_transition(*args, **kwargs):
        if not admitted:
            admitted.append(
                declare(
                    concurrent,
                    stopped.id if same_session else neighbor.id,
                    parent_task_id=parent.id,
                )
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", admit_before_first_transition)
    with pytest.raises(TaskRefusal) as refused:
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert refused.value.reason_codes == ("CHILD_TASKS_OPEN",)
    assert tasks.get(parent.id) == parent
    assert tasks.get(child.id) == child
    assert len(admitted) == 1
    assert tasks.get(admitted[0].id) == admitted[0]


def test_stop_abandons_only_session_running_tasks(tasks, conversation_store):
    stopped = conversation_store.create_conversation(runner_id="shared")
    neighbor = conversation_store.create_conversation(runner_id="shared")
    active = [declare(tasks, stopped.id) for _ in range(2)]
    preserved = [
        declare(tasks, stopped.id, state)
        for state in ("draft", "ready", "succeeded", "failed", "abandoned")
    ] + [declare(tasks, neighbor.id)]
    changed = tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="shared")
    assert {task.id for task in changed} == {task.id for task in active}
    for task in changed:
        assert task.state == "abandoned"
        assert task.terminal_reason == "emergency_stop"
        assert task.closed_at is not None
        assert task.attempts == 1
        assert tasks.list_checks(task.id) == []
    assert [tasks.get(task.id) for task in preserved] == preserved
    assert tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="shared") == []


@pytest.mark.parametrize("binding", [None, "new-runner"])
def test_changed_or_cleared_binding_refuses_stale_stop(tasks, conversation_store, binding):
    stopped = conversation_store.create_conversation(runner_id="old-runner")
    task = declare(tasks, stopped.id)
    conversation_store.clear_runner_id(stopped.id)
    if binding:
        conversation_store.set_runner_id(stopped.id, binding)
    with pytest.raises(TaskRefusal, match="binding"):
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="old-runner")
    assert tasks.get(task.id) == task


def test_initially_unbound_confirmed_stop_can_reconcile(tasks, conversation_store):
    stopped = conversation_store.create_conversation()
    task = declare(tasks, stopped.id)
    changed = tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id=None)
    assert [item.id for item in changed] == [task.id]


def test_initially_unbound_stop_cannot_close_new_runner(tasks, conversation_store):
    stopped = conversation_store.create_conversation()
    task = declare(tasks, stopped.id)
    conversation_store.set_runner_id(stopped.id, "new-runner")
    with pytest.raises(TaskRefusal):
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id=None)
    assert tasks.get(task.id) == task


def test_stop_includes_task_declared_before_confirmation(tasks, conversation_store):
    stopped = conversation_store.create_conversation(runner_id="runner")
    first = declare(tasks, stopped.id)
    late = declare(tasks, stopped.id)
    changed = tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert {item.id for item in changed} == {first.id, late.id}


def test_stop_rejects_missing_session_and_non_stop_reason(tasks, conversation_store):
    with pytest.raises(TaskRefusal):
        tasks.abandon_running_tasks_for_session("0" * 32, expected_runner_id=None)
    stopped = conversation_store.create_conversation()
    task = declare(tasks, stopped.id)
    with pytest.raises(ValueError):
        tasks.abandon_running_tasks_for_session(
            stopped.id, expected_runner_id=None, reason_code="runner_exited"
        )
    assert tasks.get(task.id) == task


@pytest.mark.parametrize("winner", ["attempt", "rebind", "runner", "clear", "succeeded"])
def test_stop_cas_preserves_concurrent_winner(
    tasks, conversation_store, db_uri, monkeypatch, winner
):
    stopped = conversation_store.create_conversation(runner_id="runner")
    other = conversation_store.create_conversation(runner_id="runner")
    parent = declare(tasks, stopped.id)
    task = declare(tasks, stopped.id, parent_task_id=parent.id)
    concurrent = SqlAlchemyTaskStore(db_uri)
    original = tasks._transition_row
    won = []

    def race(*args, **kwargs):
        if winner == "attempt":
            concurrent.transition(task.id, "ready")
            concurrent.transition(task.id, "running")
        elif winner == "rebind":
            concurrent.bind_conversation(task.id, other.id)
        elif winner in ("runner", "clear"):
            conversation_store.clear_runner_id(stopped.id)
            if winner == "runner":
                conversation_store.set_runner_id(stopped.id, "new-runner")
        else:
            concurrent.record_check(task.id, outcome="passed", provenance="platform_observed")
            concurrent.transition(task.id, "succeeded", terminal_reason="verified")
        won.append(concurrent.get(task.id))
        return original(*args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", race)
    with pytest.raises(TaskRefusal):
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert tasks.get(task.id) == won[0]
    assert tasks.get(parent.id) == parent


def test_batch_rolls_back_if_later_transition_fails(tasks, conversation_store, monkeypatch):
    stopped = conversation_store.create_conversation(runner_id="runner")
    before = [declare(tasks, stopped.id) for _ in range(2)]
    original = tasks._transition_row
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("storage failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(tasks, "_transition_row", fail_second)
    with pytest.raises(RuntimeError, match="storage failure"):
        tasks.abandon_running_tasks_for_session(stopped.id, expected_runner_id="runner")
    assert [tasks.get(task.id) for task in before] == before


@pytest.mark.asyncio
async def test_server_seam_reconciles_and_propagates_refusal(tasks, conversation_store):
    from omnigent.server.task_reconciliation import reconcile_stopped_session_tasks

    stopped = conversation_store.create_conversation(runner_id="runner")
    task = declare(tasks, stopped.id)
    with pytest.raises(TaskRefusal):
        await reconcile_stopped_session_tasks(tasks, stopped.id, expected_runner_id="wrong")
    assert tasks.get(task.id) == task
    await reconcile_stopped_session_tasks(tasks, stopped.id, expected_runner_id="runner")
    assert tasks.get(task.id).state == "abandoned"
    await reconcile_stopped_session_tasks(None, stopped.id, expected_runner_id="runner")
