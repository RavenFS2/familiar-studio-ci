"""Task store: durable persistence for units of work and their verdicts.

FS-TASK-ENTITY-01. The contract is shaped by one rule: **no caller
writes ``state`` directly.** Every lifecycle change goes through
:meth:`TaskStore.transition`, which evaluates the edge with
:func:`omnigent.orchestration.task_acceptance.evaluate_task_transition`
inside the transaction that reads the current row — so the gate cannot
be skipped by a new caller, a route added later, or a runner branch that
never heard of it.

Acceptance checks are append-only: :meth:`TaskStore.record_check` adds,
and there is no update and no delete. A task's ``attempt`` and ``kind``
on a check are stamped by the store from the task's own row, never taken
from the caller, so a stale or forged attempt number cannot be used to
close work that was never verified.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any

from omnigent.entities import Task, TaskAcceptanceCheck, TaskOutcome

#: A platform observation is meaningful only when the runner that made it is
#: still bound to the task's conversation.
PLATFORM_OBSERVATION_RUNNER_REQUIRED = "PLATFORM_OBSERVATION_RUNNER_REQUIRED"


class TaskRefusal(Exception):
    """A task operation the rules refused.

    Raised instead of returning a decision object so a caller cannot
    proceed by ignoring a result it did not read. The reason codes are
    the evaluator's own, in
    :data:`~omnigent.orchestration.task_acceptance.REASON_CODE_ORDER`.

    :param reason_codes: Why the operation was refused.
    :param message: Human-readable summary for logs and API errors.
    :param details: Lines naming exactly what is wrong, each about one
        field. A code says what kind of problem occurred; only these say
        which field to fix.
    """

    def __init__(
        self,
        reason_codes: Sequence[str],
        message: str = "",
        details: Sequence[str] = (),
    ) -> None:
        self.reason_codes: tuple[str, ...] = tuple(reason_codes)
        self.details: tuple[str, ...] = tuple(details)
        super().__init__(message or f"Task operation refused: {', '.join(self.reason_codes)}")


class TaskStore(ABC):
    """Abstract base for task persistence."""

    def reconcile_tasks(self, *, expected=None, dry_run=True, actor=None, now=None):
        """Preview or atomically apply a server-observed stale-work classification."""
        raise NotImplementedError("Reconciliation is unavailable for this store")

    def __init__(self, storage_location: str) -> None:
        """Initialize the task store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    @abstractmethod
    def create(
        self,
        *,
        goal: str,
        acceptance_kind: str,
        acceptance_spec: Mapping[str, Any],
        max_attempts: int = 1,
        conversation_id: str | None = None,
        parent_task_id: str | None = None,
        created_by: str | None = None,
        now: int | None = None,
    ) -> Task:
        """Declare a task. It is always created in ``draft``.

        A task is born un-runnable on purpose: ``draft`` is the only
        state in which its acceptance criterion may still change, and
        reaching ``ready`` requires that criterion to be well-formed.
        A caller that wants a runnable task calls :meth:`transition` to
        ``ready`` and reads the refusal if the criterion does not hold.

        :param goal: What is being asked for, in the requester's words.
        :param acceptance_kind: One of
            :data:`~omnigent.orchestration.task_acceptance.ACCEPTANCE_KINDS`.
            Not validated here — an unusable criterion is allowed to
            exist in ``draft`` so it can be corrected; it is refused at
            the ``ready`` edge.
        :param acceptance_spec: The kind-specific criterion.
        :param max_attempts: Attempt budget, at least 1.
        :param conversation_id: Session to bind the task to, or ``None``.
        :param parent_task_id: The task this was decomposed from.
        :param created_by: Attribution for the declaring user.
        :param now: Unix timestamp (seconds) to stamp; defaults to the
            current time.
        :returns: The persisted :class:`Task` in ``draft``.
        :raises TaskRefusal: When ``max_attempts`` is below 1 or ``goal``
            is empty.
        """
        ...

    @abstractmethod
    def get(self, task_id: str) -> Task | None:
        """Fetch one task by id.

        :param task_id: Bare 32-char hex task id.
        :returns: The :class:`Task`, or ``None`` when it does not exist.
        """
        ...

    @abstractmethod
    def list_tasks(
        self,
        *,
        conversation_id: str | None = None,
        parent_task_id: str | None = None,
        states: Sequence[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        """List tasks, newest first, with optional filters.

        :param conversation_id: Restrict to tasks bound to this session.
        :param parent_task_id: Restrict to children of this task.
        :param states: Restrict to these lifecycle states.
        :param limit: Maximum rows to return.
        :param offset: Rows to skip, for paging.
        :returns: Matching tasks ordered by ``created_at`` descending
            with ``id`` as the same-second tiebreaker.
        """
        ...

    @abstractmethod
    def list_running_runner_ids(self, host_id: str) -> list[str]:
        """Return distinct runners carrying running tasks on this host."""
        ...

    def current_for_conversations(self, conversation_ids: Sequence[str]) -> dict[str, Task]:
        """Project open work first, then latest closed work, for each session."""
        result = {}
        for conversation_id in conversation_ids:
            rows = self.list_tasks(conversation_id=conversation_id, states=["running"], limit=1)
            if not rows:
                rows = self.list_tasks(
                    conversation_id=conversation_id, states=["ready", "draft"], limit=1
                )
            if not rows:
                rows = self.list_tasks(conversation_id=conversation_id, limit=1)
            if rows:
                result[conversation_id] = rows[0]
        return result

    @abstractmethod
    def host_id_for_runner(self, runner_id: str) -> str | None:
        """Return the host a runner's running tasks are bound to.

        The reverse of :meth:`list_running_runner_ids`, so a runner that
        drops can be asked about immediately instead of waiting for its
        host to reconnect. Only sessions carrying a running task are
        considered: a runner with no open attempt has nothing to
        reconcile and needs no host.

        :param runner_id: The runner whose host is wanted.
        :returns: The host id, or ``None`` when no running task is bound
            to this runner or none of them records a host.
        """
        ...

    @abstractmethod
    def fail_running_tasks_for_runner(
        self,
        runner_id: str,
        *,
        reason_code: str,
        host_id: str | None = None,
        now: int | None = None,
    ) -> list[Task]:
        """Reconcile interrupted attempts after the server proves runner death.

        A running task with attempt budget left returns to ``ready`` (the
        retry edge) so it can be resumed; one whose budget is spent closes
        ``failed``. Only running tasks still bound to this runner and
        optional host may change. Concurrent completion, retry or rebind
        wins over a stale observation. Returns only tasks changed by this
        call.
        """
        ...

    @abstractmethod
    def abandon_running_tasks_for_session(
        self,
        session_id: str,
        *,
        expected_runner_id: str | None,
        reason_code: str = "emergency_stop",
    ) -> list[Task]:
        """Abandon running tasks after a confirmed, session-scoped stop.

        The caller holds the stop barrier and passes the binding captured
        before stopping. Call before clearing that binding. A cleared or
        superseded binding refuses reconciliation, including NULL unless
        NULL was the original binding. Missing sessions also refuse.
        Reads and transitions share one transaction; concurrent changes
        refuse the whole batch so the caller can report incomplete/retry.
        """
        ...

    @abstractmethod
    def abandon_cancelled_attempt(
        self, task_id: str, *, conversation_id: str, attempts: int, runner_id: str
    ) -> Task | None:
        """Close a confirmed cancelled child attempt, only while its binding matches."""
        ...

    @abstractmethod
    def set_acceptance(
        self,
        task_id: str,
        *,
        acceptance_kind: str,
        acceptance_spec: Mapping[str, Any],
        now: int | None = None,
    ) -> Task:
        """Re-declare a draft task's acceptance criterion.

        Allowed in ``draft`` only. Once a task is runnable its definition
        of done is fixed: moving the goalposts mid-attempt is how work
        gets declared complete without being complete.

        :param task_id: The task to amend.
        :param acceptance_kind: The new kind.
        :param acceptance_spec: The new kind-specific criterion.
        :param now: Unix timestamp (seconds); defaults to now.
        :returns: The updated :class:`Task`.
        :raises KeyError: When the task does not exist.
        :raises TaskRefusal: When the task is not in ``draft``, or the
            new criterion is not well-formed.
        """
        ...

    @abstractmethod
    def bind_conversation(
        self, task_id: str, conversation_id: str | None, *, now: int | None = None
    ) -> Task:
        """Point an open task at the session currently carrying it.

        Rebinding is normal, not exceptional: the session that started
        the work is not the session that has to finish it after a
        restart, a compaction, or a handover to another harness.

        :param task_id: The task to bind.
        :param conversation_id: The session id, or ``None`` to unbind.
        :param now: Unix timestamp (seconds); defaults to now.
        :returns: The updated :class:`Task`.
        :raises KeyError: When the task does not exist.
        :raises TaskRefusal: When the task is already closed.
        """
        ...

    @abstractmethod
    def transition(
        self,
        task_id: str,
        target_state: str,
        *,
        terminal_reason: str | None = None,
        now: int | None = None,
    ) -> Task:
        """Apply one lifecycle change, or refuse it.

        The only way ``state`` ever changes. The current row, its
        attempt counter, and its latest passing acceptance check are
        read in the same transaction that writes the new state, so the
        decision cannot be made against facts that have since moved.

        :param task_id: The task to transition.
        :param target_state: One of
            :data:`~omnigent.orchestration.task_acceptance.STATES`.
        :param terminal_reason: Required when ``target_state`` closes
            the task; ignored otherwise.
        :param now: Unix timestamp (seconds); defaults to now.
        :returns: The updated :class:`Task`.
        :raises KeyError: When the task does not exist.
        :raises TaskRefusal: With the evaluator's reason codes. Nothing
            is written when the transition is refused.
        """
        ...

    def transition_recovery(
        self,
        task_id: str,
        target_state: str,
        *,
        runner_id: str,
        expected_attempt: int,
        check_id: str | None = None,
    ) -> Task:
        """Atomically fence recovery to the current runner, attempt and receipt.

        Stores without transactional recovery must refuse rather than replay.
        """
        del task_id, target_state, runner_id, expected_attempt, check_id
        raise TaskRefusal(("RECOVERY_UNAVAILABLE",), "Store cannot fence recovery")

    @abstractmethod
    def record_check(
        self,
        task_id: str,
        *,
        outcome: str,
        provenance: str,
        detail: Mapping[str, Any] | None = None,
        evidence: str | None = None,
        created_by: str | None = None,
        now: int | None = None,
    ) -> TaskAcceptanceCheck:
        """Append one acceptance-check result to a task.

        The check's ``attempt`` and ``kind`` are stamped from the task's
        own row inside the transaction — never taken from the caller —
        so a check cannot claim to belong to an attempt other than the
        one that is actually running.

        :param task_id: The task the check was performed for.
        :param outcome: One of
            :data:`~omnigent.orchestration.task_acceptance.CHECK_OUTCOMES`.
        :param provenance: One of
            :data:`~omnigent.orchestration.task_acceptance.PROVENANCE_TIERS`.
        :param detail: Kind-specific facts, e.g. ``{"exit_code": 0}``.
        :param evidence: Where the outcome can be re-read.
        :param created_by: Attribution for the recording user.
        :param now: Unix timestamp (seconds); defaults to now.
        :returns: The persisted :class:`TaskAcceptanceCheck`.
        :raises KeyError: When the task does not exist.
        :raises TaskRefusal: On an unknown outcome or provenance tier, or
            when the task is already closed.
        """
        ...

    @abstractmethod
    def record_platform_check_for_runner(
        self,
        task_id: str,
        *,
        runner_id: str,
        outcome: str,
        detail: Mapping[str, Any] | None = None,
        evidence: str | None = None,
        created_by: str | None = None,
        now: int | None = None,
    ) -> TaskAcceptanceCheck:
        """Append a platform observation from the task's currently bound runner.

        A caller with ordinary server access may report its own result or a
        human attestation, but cannot manufacture platform provenance. The
        store verifies the runner lease at the append point.
        """
        ...

    @abstractmethod
    def list_checks(self, task_id: str) -> list[TaskAcceptanceCheck]:
        """Return every acceptance check recorded for a task.

        :param task_id: The task to read.
        :returns: Checks ordered by ``created_at`` ascending with ``id``
            as the same-second tiebreaker.
        """
        ...

    @abstractmethod
    def backlog_metrics(self, *, now: int, stalled_after_s: int) -> dict[str, Any]:
        """Return all-time stalled and recovery attention counts, without pagination."""
        ...

    @abstractmethod
    def outcomes(
        self,
        *,
        since: int | None = None,
        until: int | None = None,
        limit: int = 10_000,
    ) -> list[TaskOutcome]:
        """Return the completion facts for tasks declared in a window.

        The read a completion metric needs, resolved in the store rather
        than by paging tasks and their check logs from a caller. For a
        succeeded task, ``closing_provenance`` is the tier of the passing
        check on its final attempt — what the success rests on.

        :param since: Inclusive lower bound on ``created_at`` (seconds),
            or ``None`` for no lower bound.
        :param until: Exclusive upper bound on ``created_at``, or
            ``None`` for no upper bound.
        :param limit: Maximum tasks to read, newest first. A bound, not a
            page: a metric over a truncated window is wrong, so callers
            that hit it should narrow the window instead.
        :returns: One :class:`~omnigent.entities.task.TaskOutcome` per
            task, newest first.
        """
        ...

    @abstractmethod
    def latest_passing_check(self, task_id: str) -> TaskAcceptanceCheck | None:
        """Return the most recent passing check for a task.

        :param task_id: The task to read.
        :returns: The newest check whose outcome is
            :data:`~omnigent.orchestration.task_acceptance.CHECK_PASSED`,
            or ``None`` when the task has never passed one.
        """
        ...
