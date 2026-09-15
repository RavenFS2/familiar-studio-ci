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
