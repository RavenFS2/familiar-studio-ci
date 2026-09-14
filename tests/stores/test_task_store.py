"""Tests for the task store's lifecycle gate (FS-TASK-ENTITY-01).

The store is the only place a task's ``state`` is written, so these
tests are where the two defining refusals are proven: a task cannot
become runnable without a usable acceptance criterion, and it cannot be
closed as succeeded without a passing check on the attempt that is
actually running.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from omnigent.entities import TaskAcceptanceCheck
from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_MANUAL,
    CHECK_FAILED,
    CHECK_PASSED,
    DRAFT,
    FAILED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    SUCCEEDED,
    TRANSITION_ACCEPTANCE_INVALID,
    TRANSITION_ACCEPTANCE_NOT_PASSED,
    TRANSITION_ACCEPTANCE_STALE_ATTEMPT,
    TRANSITION_ATTEMPTS_EXHAUSTED,
    TRANSITION_MANUAL_NEEDS_HUMAN,
    TRANSITION_NOT_ALLOWED,
    TRANSITION_TERMINAL_IMMUTABLE,
    TRANSITION_TERMINAL_REASON_MISSING,
)
from omnigent.stores.task_store import PLATFORM_OBSERVATION_RUNNER_REQUIRED, TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import (
    SEQUENCE_CONTENTION,
    SqlAlchemyTaskStore,
)

_GOOD_COMMAND = {"command": "pytest -q tests/foo", "expected_exit_code": 0}


@pytest.fixture()
def task_store(db_uri: str) -> SqlAlchemyTaskStore:
    """
    :returns: A SqlAlchemyTaskStore backed by the test database.
    """
    return SqlAlchemyTaskStore(db_uri)


def _declare(store: SqlAlchemyTaskStore, **overrides: object) -> str:
    """Declare a task with a usable command criterion.

    :param store: The store under test.
    :param overrides: Fields to override on the declaration.
    :returns: The new task's id.
    """
    kwargs: dict = {
        "goal": "Make the failing suite green",
        "acceptance_kind": ACCEPTANCE_COMMAND,
        "acceptance_spec": _GOOD_COMMAND,
    }
    kwargs.update(overrides)
    return store.create(**kwargs).id


def _start(store: SqlAlchemyTaskStore, task_id: str) -> None:
    """Take a freshly declared task to ``running``.

    :param store: The store under test.
    :param task_id: The task to start.
    """
    store.transition(task_id, READY)
    store.transition(task_id, RUNNING)


# ── declaration ──────────────────────────────────────────────────────


def test_cancel_snapshot_abandons_only_matching_running_attempt(task_store, conversation_store):
    child = conversation_store.create_conversation(runner_id="runner-cancel")
    task_id = _declare(task_store, conversation_id=child.id)
    _start(task_store, task_id)
    # No session bound to the reporting runner: fail closed.
    assert (
        task_store.abandon_cancelled_attempt(
            task_id, conversation_id=child.id, attempts=1, runner_id="foreign"
        )
        is None
    )
    assert task_store.get(task_id).state == RUNNING
    changed = task_store.abandon_cancelled_attempt(
        task_id, conversation_id=child.id, attempts=1, runner_id="runner-cancel"
    )
    assert changed.state == ABANDONED
    assert (
        task_store.abandon_cancelled_attempt(
            task_id, conversation_id=child.id, attempts=1, runner_id="runner-cancel"
        )
        is None
    )


def test_platform_check_refuses_a_runner_rebound_before_the_fence(
    task_store, conversation_store
) -> None:
    """A runner handover invalidates an old runner's platform receipt."""
    conversation = conversation_store.create_conversation(runner_id="runner-old")
    task_id = _declare(task_store, conversation_id=conversation.id)
    _start(task_store, task_id)
    conversation_store.clear_runner_id(conversation.id)
    conversation_store.set_runner_id(conversation.id, "runner-new")

    with pytest.raises(TaskRefusal) as raised:
        task_store.record_platform_check_for_runner(
            task_id, runner_id="runner-old", outcome=CHECK_PASSED
        )

    assert raised.value.reason_codes == (PLATFORM_OBSERVATION_RUNNER_REQUIRED,)
    assert task_store.list_checks(task_id) == []


@pytest.mark.parametrize("winner", ["new_attempt", "rebind", "succeeded", "failed"])
def test_cancel_snapshot_preserves_newer_or_terminal_task(task_store, conversation_store, winner):
    child = conversation_store.create_conversation(runner_id="runner-cancel")
    task_id = _declare(task_store, conversation_id=child.id, max_attempts=3)
    _start(task_store, task_id)
    if winner == "new_attempt":
        task_store.transition(task_id, READY)
        task_store.transition(task_id, RUNNING)
    elif winner == "rebind":
        task_store.bind_conversation(task_id, conversation_store.create_conversation().id)
    else:
        if winner == "succeeded":
            task_store.record_check(
                task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_AGENT_REPORTED
            )
        task_store.transition(task_id, winner, terminal_reason="authoritative winner")
    before = task_store.get(task_id)
    assert (
        task_store.abandon_cancelled_attempt(
            task_id, conversation_id=child.id, attempts=1, runner_id="runner-cancel"
        )
        is None
    )
    assert task_store.get(task_id) == before


def test_task_is_born_in_draft(task_store: SqlAlchemyTaskStore) -> None:
    """A declared task starts un-runnable, with no attempts spent."""
    task = task_store.create(
        goal="Ship the thing",
        acceptance_kind=ACCEPTANCE_COMMAND,
        acceptance_spec=_GOOD_COMMAND,
        max_attempts=3,
    )
    assert task.state == DRAFT
    assert task.attempts == 0
    assert task.closed_at is None
    assert task.terminal_reason is None
    assert task_store.get(task.id) == task


def test_empty_goal_is_refused(task_store: SqlAlchemyTaskStore) -> None:
    """A task with nothing asked for is not a task."""
    with pytest.raises(TaskRefusal):
        task_store.create(
            goal="   ",
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec=_GOOD_COMMAND,
        )


def test_zero_attempt_budget_is_refused(task_store: SqlAlchemyTaskStore) -> None:
    """A task that may never be attempted cannot be declared."""
    with pytest.raises(TaskRefusal):
        task_store.create(
            goal="Ship the thing",
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec=_GOOD_COMMAND,
            max_attempts=0,
        )


# ── the acceptance gate ──────────────────────────────────────────────


def test_task_without_usable_acceptance_cannot_become_ready(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """The defining refusal: no checkable "done", no start."""
    task_id = _declare(task_store, acceptance_kind="command", acceptance_spec={})
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, READY)
    assert TRANSITION_ACCEPTANCE_INVALID in refusal.value.reason_codes
    assert task_store.get(task_id).state == DRAFT


def test_acceptance_can_be_repaired_in_draft_then_started(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """A bad criterion is correctable while the task is still a draft."""
    task_id = _declare(task_store, acceptance_spec={})
    task_store.set_acceptance(
        task_id, acceptance_kind=ACCEPTANCE_COMMAND, acceptance_spec=_GOOD_COMMAND
    )
    assert task_store.transition(task_id, READY).state == READY


def test_acceptance_is_frozen_once_runnable(task_store: SqlAlchemyTaskStore) -> None:
    """Moving the goalposts after the start is how work fakes completion."""
    task_id = _declare(task_store)
    task_store.transition(task_id, READY)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.set_acceptance(
            task_id,
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec={"command": "true"},
        )
    assert TRANSITION_NOT_ALLOWED in refusal.value.reason_codes


# ── closing ──────────────────────────────────────────────────────────


def test_succeeded_requires_a_passing_check(task_store: SqlAlchemyTaskStore) -> None:
    """Success is a fact about evidence, not a state a caller may assert."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, SUCCEEDED, terminal_reason="done")
    assert TRANSITION_ACCEPTANCE_NOT_PASSED in refusal.value.reason_codes
    assert task_store.get(task_id).state == RUNNING


def test_new_failed_check_invalidates_an_earlier_pass(task_store: SqlAlchemyTaskStore) -> None:
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.record_check(task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_AGENT_REPORTED)
    task_store.record_check(task_id, outcome=CHECK_FAILED, provenance=PROVENANCE_AGENT_REPORTED)

    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, SUCCEEDED, terminal_reason="done")

    assert TRANSITION_ACCEPTANCE_NOT_PASSED in refusal.value.reason_codes
    assert task_store.get(task_id).state == RUNNING


def test_failed_check_does_not_close_the_task(task_store: SqlAlchemyTaskStore) -> None:
    """A recorded check only closes work when it passed."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.record_check(
        task_id,
        outcome=CHECK_FAILED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail={"exit_code": 1},
    )
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, SUCCEEDED, terminal_reason="done")
    assert TRANSITION_ACCEPTANCE_NOT_PASSED in refusal.value.reason_codes


def test_passing_check_closes_the_task(task_store: SqlAlchemyTaskStore) -> None:
    """The whole point: a verified task closes with a verdict and a reason."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    check = task_store.record_check(
        task_id,
        outcome=CHECK_PASSED,
        provenance=PROVENANCE_PLATFORM_OBSERVED,
        detail={"exit_code": 0},
        evidence="artifacts/pytest.log",
    )
    assert check.attempt == 1
    assert check.kind == ACCEPTANCE_COMMAND
    task = task_store.transition(task_id, SUCCEEDED, terminal_reason="acceptance command passed")
    assert task.state == SUCCEEDED
    assert task.terminal_reason == "acceptance command passed"
    assert task.closed_at is not None


def test_check_from_an_earlier_attempt_does_not_carry_over(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """A pass from attempt 1 says nothing about the code running in attempt 2."""
    task_id = _declare(task_store, max_attempts=2)
    _start(task_store, task_id)
    task_store.record_check(task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED)
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, SUCCEEDED, terminal_reason="stale pass")
    assert TRANSITION_ACCEPTANCE_STALE_ATTEMPT in refusal.value.reason_codes


def test_manual_acceptance_cannot_be_signed_by_a_machine(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """A human-decided criterion needs a human-attested check."""
    task_id = _declare(
        task_store,
        acceptance_kind=ACCEPTANCE_MANUAL,
        acceptance_spec={"instructions": "Open the clip and confirm the cut lands"},
    )
    _start(task_store, task_id)
    task_store.record_check(task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_AGENT_REPORTED)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, SUCCEEDED, terminal_reason="agent says so")
    assert TRANSITION_MANUAL_NEEDS_HUMAN in refusal.value.reason_codes

    task_store.record_check(
        task_id,
        outcome=CHECK_PASSED,
        provenance=PROVENANCE_HUMAN_ATTESTED,
        created_by="vy@whocpa.asia",
    )
    assert task_store.transition(task_id, SUCCEEDED, terminal_reason="reviewed").state == SUCCEEDED


def test_closing_requires_a_reason(task_store: SqlAlchemyTaskStore) -> None:
    """A verdict without a reason is not a record anyone can act on."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, FAILED)
    assert TRANSITION_TERMINAL_REASON_MISSING in refusal.value.reason_codes


def test_closed_task_is_immutable(task_store: SqlAlchemyTaskStore) -> None:
    """Nothing reopens a closed task, and nothing appends evidence to it."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.transition(task_id, FAILED, terminal_reason="gave up")
    for target in (RUNNING, READY, SUCCEEDED, ABANDONED):
        with pytest.raises(TaskRefusal) as refusal:
            task_store.transition(task_id, target, terminal_reason="reopen")
        assert TRANSITION_TERMINAL_IMMUTABLE in refusal.value.reason_codes
    with pytest.raises(TaskRefusal):
        task_store.record_check(
            task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED
        )


# ── attempt budget ───────────────────────────────────────────────────


def test_attempt_budget_is_spent_and_enforced(task_store: SqlAlchemyTaskStore) -> None:
    """An exhausted task can only close; it cannot spin."""
    task_id = _declare(task_store, max_attempts=1)
    _start(task_store, task_id)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.transition(task_id, READY)
    assert TRANSITION_ATTEMPTS_EXHAUSTED in refusal.value.reason_codes
    assert task_store.transition(task_id, FAILED, terminal_reason="budget spent").state == FAILED


def test_retry_consumes_the_budget(task_store: SqlAlchemyTaskStore) -> None:
    """Each start costs one attempt, and the counter is what the gate reads."""
    task_id = _declare(task_store, max_attempts=2)
    _start(task_store, task_id)
    assert task_store.get(task_id).attempts == 1
    task_store.transition(task_id, READY)
    assert task_store.get(task_id).attempts == 1
    task_store.transition(task_id, RUNNING)
    assert task_store.get(task_id).attempts == 2
    with pytest.raises(TaskRefusal):
        task_store.transition(task_id, READY)


# ── survival and listing ─────────────────────────────────────────────


def test_task_outlives_and_rebinds_its_session(task_store: SqlAlchemyTaskStore) -> None:
    """The work is tracked, not the transport: a task can change sessions."""
    first_session = "a" * 32
    second_session = "b" * 32
    task_id = _declare(task_store, conversation_id=first_session)
    _start(task_store, task_id)
    task = task_store.bind_conversation(task_id, second_session)
    assert task.conversation_id == second_session
    assert task.state == RUNNING
    assert [t.id for t in task_store.list_tasks(conversation_id=second_session)] == [task_id]
    assert task_store.list_tasks(conversation_id=first_session) == []


def test_listing_filters_by_state_and_parent(task_store: SqlAlchemyTaskStore) -> None:
    """The completion metric reads this listing, so its filters must hold."""
    root = _declare(task_store)
    child = _declare(task_store, parent_task_id=root)
    _start(task_store, root)
    _start(task_store, child)
    task_store.transition(child, FAILED, terminal_reason="nope")
    assert [t.id for t in task_store.list_tasks(parent_task_id=root)] == [child]
    assert [t.id for t in task_store.list_tasks(states=[FAILED])] == [child]
    assert [t.id for t in task_store.list_tasks(states=[RUNNING])] == [root]


def test_checks_are_append_only_and_ordered(task_store: SqlAlchemyTaskStore) -> None:
    """Every evaluation survives, including the ones that failed."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    task_store.record_check(
        task_id, outcome=CHECK_FAILED, provenance=PROVENANCE_PLATFORM_OBSERVED, now=100
    )
    task_store.record_check(
        task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED, now=200
    )
    checks = task_store.list_checks(task_id)
    assert [c.outcome for c in checks] == [CHECK_FAILED, CHECK_PASSED]
    assert [c.seq for c in checks] == [1, 2]
    latest = task_store.latest_passing_check(task_id)
    assert latest is not None and latest.created_at == 200


def test_check_order_survives_a_same_second_burst(task_store: SqlAlchemyTaskStore) -> None:
    """The clock is seconds-granular, so insertion order rides on ``seq``."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    for index in range(5):
        task_store.record_check(
            task_id,
            outcome=CHECK_FAILED,
            provenance=PROVENANCE_PLATFORM_OBSERVED,
            detail={"index": index},
            now=1_700_000_000,
        )
    checks = task_store.list_checks(task_id)
    assert [c.seq for c in checks] == [1, 2, 3, 4, 5]
    assert [c.detail["index"] for c in checks] == [0, 1, 2, 3, 4]


def test_unknown_check_vocabulary_is_refused(task_store: SqlAlchemyTaskStore) -> None:
    """An unreadable outcome or tier must never reach the table."""
    task_id = _declare(task_store)
    _start(task_store, task_id)
    with pytest.raises(TaskRefusal):
        task_store.record_check(
            task_id, outcome="probably-fine", provenance=PROVENANCE_PLATFORM_OBSERVED
        )
    with pytest.raises(TaskRefusal):
        task_store.record_check(task_id, outcome=CHECK_PASSED, provenance="vibes")


def test_missing_task_raises_key_error(task_store: SqlAlchemyTaskStore) -> None:
    """A caller asking about a task that does not exist gets a hard error."""
    assert task_store.get("f" * 32) is None
    with pytest.raises(KeyError):
        task_store.transition("f" * 32, READY)


def test_record_check_retries_when_another_writer_claims_the_sequence(
    task_store: SqlAlchemyTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost race on the sequence is retried, not surfaced as a failure.

    :param task_store: The store under test.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    task_id = _declare(task_store)
    _start(task_store, task_id)
    original = task_store._append_check
    lost_once = {"done": False}

    def flaky(*args: object, **kwargs: object) -> TaskAcceptanceCheck:
        if not lost_once["done"]:
            lost_once["done"] = True
            raise IntegrityError("insert", {}, Exception("uq_task_acceptance_check_seq"))
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(task_store, "_append_check", flaky)
    check = task_store.record_check(
        task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED
    )
    assert lost_once["done"]
    assert check.seq == 1
    assert task_store.transition(task_id, SUCCEEDED, terminal_reason="passed").state == SUCCEEDED


def test_persistent_sequence_contention_is_refused_not_mis_ordered(
    task_store: SqlAlchemyTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing every retry refuses; it never writes a duplicate position.

    :param task_store: The store under test.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    task_id = _declare(task_store)
    _start(task_store, task_id)

    def always_loses(*args: object, **kwargs: object) -> TaskAcceptanceCheck:
        raise IntegrityError("insert", {}, Exception("uq_task_acceptance_check_seq"))

    monkeypatch.setattr(task_store, "_append_check", always_loses)
    with pytest.raises(TaskRefusal) as refusal:
        task_store.record_check(
            task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED
        )
    assert SEQUENCE_CONTENTION in refusal.value.reason_codes
    assert task_store.list_checks(task_id) == []
