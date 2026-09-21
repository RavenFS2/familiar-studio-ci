"""The store persists paused attempts and closes them on an emergency stop."""

from __future__ import annotations

import pytest

from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    CHECK_BLOCKED,
    FAILED,
    PROVENANCE_AGENT_REPORTED,
    READY,
    RUNNING,
    WAITING_EXTERNAL,
    WAITING_STATES,
)
from omnigent.stores.task_store import TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.stores.test_task_store import _declare, _start


@pytest.fixture()
def task_store(db_uri: str) -> SqlAlchemyTaskStore:
    return SqlAlchemyTaskStore(db_uri)


@pytest.mark.parametrize("waiting", WAITING_STATES)
def test_pause_and_resume_persist_without_spending_the_budget(task_store, waiting) -> None:
    task_id = _declare(task_store, max_attempts=1)
    _start(task_store, task_id)

    paused = task_store.transition(task_id, waiting)
    assert paused.state == waiting and paused.attempts == 1

    check = task_store.record_check(
        task_id,
        outcome=CHECK_BLOCKED,
        provenance=PROVENANCE_AGENT_REPORTED,
        detail={"blocker": {"kind": "external", "waiting_on": "access"}},
    )
    assert check.outcome == CHECK_BLOCKED and check.attempt == 1

    resumed = task_store.transition(task_id, RUNNING)
    assert resumed.state == RUNNING and resumed.attempts == 1, "resumption is not a retry"

    # The single granted attempt survived the pause intact, so the resumed
    # attempt can still be scored normally.
    closed = task_store.transition(task_id, FAILED, terminal_reason="criterion did not pass")
    assert closed.state == FAILED and closed.attempts == 1


def test_a_waiting_task_can_be_abandoned_but_not_failed(task_store) -> None:
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.transition(task_id, WAITING_EXTERNAL)
    with pytest.raises(TaskRefusal):
        task_store.transition(task_id, FAILED, terminal_reason="gave up")
    closed = task_store.transition(task_id, ABANDONED, terminal_reason="descoped")
    assert closed.state == ABANDONED and closed.terminal_reason == "descoped"


def test_waiting_tasks_are_listed_as_open_and_not_stalled(task_store) -> None:
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.transition(task_id, WAITING_EXTERNAL)
    listed = {t.id: t.state for t in task_store.list_tasks(states=[WAITING_EXTERNAL])}
    assert listed == {task_id: WAITING_EXTERNAL}
    metrics = task_store.backlog_metrics(now=10**12, stalled_after_s=1)
    assert metrics["waiting_open"] == 1
    assert metrics["waiting_by_state"] == {WAITING_EXTERNAL: 1}
    assert metrics["stalled_by_state"].get(WAITING_EXTERNAL) is None


def test_emergency_stop_abandons_waiting_tasks_too(task_store, conversation_store) -> None:
    """A stopped session's paused attempt is closed with the same stop reason
    as its running ones; nothing keeps saying ``waiting`` for a dead session."""
    conversation = conversation_store.create_conversation()
    task_id = _declare(task_store, conversation_id=conversation.id)
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    task_store.transition(task_id, WAITING_EXTERNAL)

    abandoned = task_store.abandon_running_tasks_for_session(
        conversation.id, expected_runner_id=None
    )
    assert [t.id for t in abandoned] == [task_id]
    assert task_store.get(task_id).state == ABANDONED
    assert task_store.get(task_id).terminal_reason == "emergency_stop"
