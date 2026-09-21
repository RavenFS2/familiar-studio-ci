"""A child can start work only beneath a live durable parent task."""

import pytest

from omnigent.stores.task_store import TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.server.routes.test_delivery_receipts import sessions

__all__ = ["sessions"]


def _declare(store: SqlAlchemyTaskStore, session: str) -> str:
    task = store.create(
        goal="Durable work",
        acceptance_kind="artifact",
        acceptance_spec={"path": "output.txt"},
        conversation_id=session,
    )
    store.transition(task.id, "ready")
    return task.id


def test_child_start_requires_parent_task(db_uri: str, sessions: dict[str, str]) -> None:
    store = SqlAlchemyTaskStore(db_uri)
    child = _declare(store, sessions["implementer"])
    with pytest.raises(TaskRefusal) as refused:
        store.transition(child, "running")
    assert "PARENT_TASK_REQUIRED" in refused.value.reason_codes
    assert store.get(child).state == "ready"


def test_child_is_bound_atomically_and_parent_cannot_close_over_it(
    db_uri: str, sessions: dict[str, str]
) -> None:
    store = SqlAlchemyTaskStore(db_uri)
    parent = _declare(store, sessions["parent"])
    store.transition(parent, "running")
    child = _declare(store, sessions["implementer"])
    started = store.transition(child, "running")
    assert started.parent_task_id == parent
    store.record_check(parent, outcome="passed", provenance="platform_observed")
    with pytest.raises(TaskRefusal) as refused:
        store.transition(parent, "succeeded", terminal_reason="claimed completion")
    assert "CHILD_TASKS_OPEN" in refused.value.reason_codes
    store.record_check(child, outcome="passed", provenance="platform_observed")
    store.transition(child, "succeeded", terminal_reason="child complete")
    assert (
        store.transition(parent, "succeeded", terminal_reason="all complete").state == "succeeded"
    )


@pytest.mark.parametrize("terminal_state", ["failed", "abandoned"])
def test_parent_terminal_transition_refuses_open_child(
    db_uri: str, sessions: dict[str, str], terminal_state: str
) -> None:
    store = SqlAlchemyTaskStore(db_uri)
    parent = _declare(store, sessions["parent"])
    store.transition(parent, "running")
    child = _declare(store, sessions["implementer"])
    store.transition(child, "running")

    with pytest.raises(TaskRefusal) as refused:
        store.transition(parent, terminal_state, terminal_reason="parent terminal")

    assert "CHILD_TASKS_OPEN" in refused.value.reason_codes
    unchanged_parent = store.get(parent)
    assert unchanged_parent.state == "running"
    assert unchanged_parent.closed_at is None
    assert store.get(child).state == "running"

    store.transition(child, "abandoned", terminal_reason="child closed")
    assert (
        store.transition(parent, terminal_state, terminal_reason="all children closed").state
        == terminal_state
    )
