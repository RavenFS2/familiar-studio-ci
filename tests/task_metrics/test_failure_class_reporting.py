"""A failure the environment caused stops counting as the work's failure.

``failed_by_cause`` splits a lost runner from everything else; everything
else was one bucket, so a missing interpreter and a failing test read the
same. The class recorded on the closing check now travels to the metric.
"""

from __future__ import annotations

import pytest

from omnigent.entities.task import TaskOutcome
from omnigent.orchestration.failure_taxonomy import ENVIRONMENT, HARNESS, PRODUCT
from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_COMMAND,
    CHECK_FAILED,
    FAILED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    SUCCEEDED,
)
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from omnigent.task_metrics.report import UNCLASSIFIED_FAILURE, build_report, render_text

_COMMAND = {"command": "pytest -q", "expected_exit_code": 0}


@pytest.fixture()
def task_store(db_uri: str) -> SqlAlchemyTaskStore:
    return SqlAlchemyTaskStore(db_uri)


def _failed_task(store: SqlAlchemyTaskStore, *, detail: dict, goal: str) -> str:
    task_id = store.create(
        goal=goal, acceptance_kind=ACCEPTANCE_COMMAND, acceptance_spec=_COMMAND
    ).id
    store.transition(task_id, READY)
    store.transition(task_id, RUNNING)
    store.record_check(
        task_id,
        outcome=CHECK_FAILED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail=detail,
    )
    store.transition(task_id, FAILED, terminal_reason="acceptance failed; budget spent")
    return task_id


def test_the_class_recorded_on_the_closing_check_reaches_the_metric(task_store) -> None:
    _failed_task(
        task_store,
        goal="failing test",
        detail={"exit_code": 1, "failure_class": {"class": PRODUCT, "signal": "exit_code: 1"}},
    )
    _failed_task(
        task_store,
        goal="missing interpreter",
        detail={
            "exit_code": 127,
            "failure_class": {"class": ENVIRONMENT, "signal": "stderr_tail: command not found"},
        },
    )
    _failed_task(task_store, goal="pre-taxonomy failure", detail={"exit_code": 1})

    report = build_report(task_store.outcomes())

    assert report.failed_by_class == {
        PRODUCT: 1,
        ENVIRONMENT: 1,
        UNCLASSIFIED_FAILURE: 1,
    }
    # The old bucket is unchanged: all three are still "not a lost runner".
    assert report.failed_by_cause == {"acceptance": 3}


def test_only_the_closing_attempts_check_counts(task_store) -> None:
    """A first attempt that died on a broken harness must not colour the
    verdict of the attempt that actually ran."""
    task_id = task_store.create(
        goal="two attempts",
        acceptance_kind=ACCEPTANCE_COMMAND,
        acceptance_spec=_COMMAND,
        max_attempts=2,
    ).id
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    task_store.record_check(
        task_id,
        outcome=CHECK_FAILED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail={"failure_class": {"class": HARNESS, "signal": "reason: no OS environment"}},
    )
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    task_store.record_check(
        task_id,
        outcome=CHECK_FAILED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail={"exit_code": 1, "failure_class": {"class": PRODUCT, "signal": "exit_code: 1"}},
    )
    task_store.transition(task_id, FAILED, terminal_reason="budget spent")

    assert build_report(task_store.outcomes()).failed_by_class == {PRODUCT: 1}


def test_a_succeeded_task_carries_no_class(task_store) -> None:
    outcome = TaskOutcome(
        task_id="t1",
        state=SUCCEEDED,
        acceptance_kind=ACCEPTANCE_COMMAND,
        machine_checkable=True,
        created_at=0,
        closed_at=1,
        closing_provenance=PROVENANCE_PLATFORM_OBSERVED,
    )
    report = build_report([outcome])
    assert report.failed_by_class == {}


def test_the_rendered_report_separates_the_work_from_its_environment() -> None:
    outcomes = [
        TaskOutcome(
            task_id="t1",
            state=FAILED,
            acceptance_kind=ACCEPTANCE_COMMAND,
            machine_checkable=True,
            created_at=0,
            closed_at=1,
            terminal_reason="acceptance failed",
            failure_class=ENVIRONMENT,
        )
    ]
    text = render_text(build_report(outcomes))
    assert "failed class" in text
    assert ENVIRONMENT in text
    assert "not the work" in text
