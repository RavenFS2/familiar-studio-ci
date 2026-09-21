"""SQLAlchemy-backed task store."""

from __future__ import annotations

import heapq
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlTask,
    SqlTaskAcceptanceCheck,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import Task, TaskAcceptanceCheck, TaskOutcome
from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    CHECK_FAILED,
    CHECK_NOT_EVALUATED,
    CHECK_OUTCOMES,
    CHECK_PASSED,
    DRAFT,
    FAILED,
    PROVENANCE_PLATFORM_OBSERVED,
    PROVENANCE_TIERS,
    READY,
    RUNNING,
    SUCCEEDED,
    TRANSITION_NOT_ALLOWED,
    TRANSITION_TERMINAL_IMMUTABLE,
    WAITING_EXTERNAL,
    WAITING_STATES,
    AcceptanceCheckFact,
    TaskTransitionRequest,
    evaluate_task_transition,
    validate_acceptance,
)
from omnigent.stores.task_store import (
    PLATFORM_OBSERVATION_RUNNER_REQUIRED,
    TaskRefusal,
    TaskStore,
)

#: Reported when a caller supplies a value outside a closed vocabulary
#: (check outcome, provenance tier). Not a lifecycle code — the
#: lifecycle evaluator never sees these, because the row would be
#: unreadable if it were written.
VALUE_NOT_RECOGNIZED = "VALUE_NOT_RECOGNIZED"

#: Reported when a task's declaration is unusable on its face: an empty
#: goal, or an attempt budget below one.
DECLARATION_INVALID = "DECLARATION_INVALID"

#: Reported when repeated writers keep winning the race for the next
#: check sequence number. Refusing beats appending a check that claims a
#: position another check already holds.
SEQUENCE_CONTENTION = "SEQUENCE_CONTENTION"

TRANSITION_CONCURRENT_UPDATE = "TRANSITION_CONCURRENT_UPDATE"

#: How many times to re-read the tail of a task's check log and retry.
_SEQ_RETRIES = 5


def _now(now: int | None) -> int:
    """Resolve a caller-supplied timestamp to seconds since the epoch.

    :param now: Explicit timestamp, or ``None`` to read the clock.
    :returns: Unix timestamp in seconds.
    """
    return int(time.time()) if now is None else now


def _partition_child_first_rows(rows: Sequence[SqlTask]) -> tuple[list[SqlTask], list[SqlTask]]:
    """Order the selected acyclic rows and separately return unresolved members."""
    selected = {row.id: row for row in rows}
    children = dict.fromkeys(selected, 0)
    for row in rows:
        parent_id = row.parent_task_id
        if parent_id is not None and parent_id in selected:
            children[parent_id] += 1
    leaves = [task_id for task_id, count in children.items() if count == 0]
    heapq.heapify(leaves)
    ordered: list[SqlTask] = []
    while leaves:
        row = selected[heapq.heappop(leaves)]
        ordered.append(row)
        parent_id = row.parent_task_id
        if parent_id is not None and parent_id in selected:
            children[parent_id] -= 1
            if children[parent_id] == 0:
                heapq.heappush(leaves, parent_id)
    unresolved = [selected[task_id] for task_id in sorted(selected) if children[task_id] > 0]
    return ordered, unresolved


def _child_first_rows(rows: Sequence[SqlTask]) -> list[SqlTask]:
    """Order only the selected graph, refusing cycles before any transition."""
    ordered, unresolved = _partition_child_first_rows(rows)
    if unresolved:
        raise TaskRefusal(
            ("CHILD_TASKS_OPEN",),
            "Selected task graph cannot be resolved child-first",
        )
    return ordered


def _task_to_entity(row: SqlTask) -> Task:
    """Convert a :class:`SqlTask` ORM row to the entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`Task` dataclass instance.
    """
    return Task(
        id=row.id,
        goal=row.goal,
        acceptance_kind=row.acceptance_kind,
        acceptance_spec=json.loads(row.acceptance_spec),
        state=row.state,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        conversation_id=row.conversation_id,
        parent_task_id=row.parent_task_id,
        terminal_reason=row.terminal_reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
        closed_at=row.closed_at,
        created_by=row.created_by,
    )


def _check_to_entity(row: SqlTaskAcceptanceCheck) -> TaskAcceptanceCheck:
    """Convert a :class:`SqlTaskAcceptanceCheck` ORM row to the entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`TaskAcceptanceCheck` dataclass instance.
    """
    return TaskAcceptanceCheck(
        id=row.id,
        task_id=row.task_id,
        seq=row.seq,
        attempt=row.attempt,
        kind=row.kind,
        outcome=row.outcome,
        provenance=row.provenance,
        detail=json.loads(row.detail),
        evidence=row.evidence,
        created_at=row.created_at,
        created_by=row.created_by,
    )


class SqlAlchemyTaskStore(TaskStore):
    """SQLAlchemy-backed implementation of :class:`TaskStore`.

    The lifecycle gate lives in :meth:`transition`: the current row, its
    attempt counter, and its latest passing acceptance check are read in
    the same session that writes the new state, so a concurrent check or
    transition cannot slip between the decision and the write.
    """

    def __init__(self, storage_location: str, *, engine: Engine | None = None) -> None:
        """Initialize the SQLAlchemy task store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        :param engine: An engine to use instead of the shared cached one.
            The default path runs Alembic to head on first open, which a
            read-only caller (the completion metric) must not do to a
            database it does not own; passing an engine is how such a
            caller stays out of the way.
        """
        super().__init__(storage_location)
        self._engine = engine if engine is not None else get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.task_store",
        )

    # ── internals ────────────────────────────────────────────────────

    def _require_row(self, session: Session, task_id: str) -> SqlTask:
        """Load one task row for update, or raise.

        :param session: The open session to read in.
        :param task_id: The task to load.
        :returns: The ORM row.
        :raises KeyError: When no such task exists in this workspace.
        """
        row = session.get(SqlTask, (current_workspace_id(), task_id))
        if row is None:
            raise KeyError(task_id)
        return row

    def _latest_passing_row(self, session: Session, task_id: str) -> SqlTaskAcceptanceCheck | None:
        """Read the newest passing check for a task inside a session.

        :param session: The open session to read in.
        :param task_id: The task to read.
        :returns: The ORM row, or ``None`` when there is no passing check.
        """
        stmt = (
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == task_id,
                SqlTaskAcceptanceCheck.outcome == CHECK_PASSED,
            )
            .order_by(
                SqlTaskAcceptanceCheck.attempt.desc(),
                SqlTaskAcceptanceCheck.seq.desc(),
            )
        )
        return session.execute(stmt).scalars().first()

    # ── contract ─────────────────────────────────────────────────────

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
        """Declare a task in ``draft``. See base class for contract."""
        if not goal.strip() or max_attempts < 1:
            raise TaskRefusal(
                (DECLARATION_INVALID,),
                "A task needs a non-empty goal and an attempt budget of at least 1",
            )
        stamp = _now(now)
        task = Task(
            id=uuid.uuid4().hex,
            goal=goal,
            acceptance_kind=acceptance_kind,
            acceptance_spec=acceptance_spec,
            state=DRAFT,
            attempts=0,
            max_attempts=max_attempts,
            conversation_id=conversation_id,
            parent_task_id=parent_task_id,
            terminal_reason=None,
            created_at=stamp,
            updated_at=stamp,
            closed_at=None,
            created_by=created_by,
        )
        with self._session("insert_task") as session:
            session.add(
                SqlTask(
                    id=task.id,
                    goal=task.goal,
                    acceptance_kind=task.acceptance_kind,
                    acceptance_spec=json.dumps(dict(task.acceptance_spec), sort_keys=True),
                    state=task.state,
                    attempts=task.attempts,
                    max_attempts=task.max_attempts,
                    conversation_id=task.conversation_id,
                    parent_task_id=task.parent_task_id,
                    terminal_reason=None,
                    created_at=task.created_at,
                    updated_at=task.updated_at,
                    closed_at=None,
                    created_by=task.created_by,
                )
            )
        return task

    def get(self, task_id: str) -> Task | None:
        """Fetch one task by id. See base class for contract."""
        with self._session("select_task_by_id") as session:
            row = session.get(SqlTask, (current_workspace_id(), task_id))
            return None if row is None else _task_to_entity(row)

    def current_for_conversations(self, conversation_ids: Sequence[str]) -> dict[str, Task]:
        """One ranked query per bounded batch; a new draft cannot hide active work."""
        result = {}
        for start in range(0, len(conversation_ids), 400):
            ranked = (
                select(
                    SqlTask.id,
                    func.row_number()
                    .over(
                        partition_by=SqlTask.conversation_id,
                        order_by=(
                            (SqlTask.state == RUNNING).desc(),
                            SqlTask.state.in_([READY, DRAFT]).desc(),
                            SqlTask.created_at.desc(),
                            SqlTask.id.desc(),
                        ),
                    )
                    .label("rank"),
                )
                .where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.conversation_id.in_(conversation_ids[start : start + 400]),
                )
                .subquery()
            )
            statement = (
                select(SqlTask)
                .join(ranked, SqlTask.id == ranked.c.id)
                .where(
                    SqlTask.workspace_id == current_workspace_id(),
                    ranked.c.rank == 1,
                )
            )
            with self._session("current_tasks_for_conversations") as session:
                for row in session.scalars(statement):
                    if row.conversation_id is not None:
                        result[row.conversation_id] = _task_to_entity(row)
        return result

    def list_tasks(
        self,
        *,
        conversation_id: str | None = None,
        parent_task_id: str | None = None,
        states: Sequence[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        """List tasks with optional filters. See base class for contract."""
        stmt = select(SqlTask).where(SqlTask.workspace_id == current_workspace_id())
        if conversation_id is not None:
            stmt = stmt.where(SqlTask.conversation_id == conversation_id)
        if parent_task_id is not None:
            stmt = stmt.where(SqlTask.parent_task_id == parent_task_id)
        if states:
            stmt = stmt.where(SqlTask.state.in_(list(states)))
        stmt = stmt.order_by(SqlTask.created_at.desc(), SqlTask.id.desc())
        stmt = stmt.limit(limit).offset(offset)
        with self._session("list_tasks") as session:
            return [_task_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def host_id_for_runner(self, runner_id: str) -> str | None:
        """Return the host carrying this runner's tasks. See base class."""
        with self._session("select_task_runner_host") as session:
            return session.execute(
                select(SqlConversationMetadata.host_id)
                .join(
                    SqlTask,
                    (SqlTask.workspace_id == SqlConversationMetadata.workspace_id)
                    & (SqlTask.conversation_id == SqlConversationMetadata.id),
                )
                .where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.state == RUNNING,
                    SqlConversationMetadata.runner_id == runner_id,
                    SqlConversationMetadata.host_id.is_not(None),
                )
                .limit(1)
            ).scalar_one_or_none()

    def list_running_runner_ids(self, host_id: str) -> list[str]:
        """Find runner leases with open attempts, grouped before host RPCs."""
        with self._session("list_running_task_runners") as session:
            host_runners = (
                select(SqlConversationMetadata.runner_id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.host_id == host_id,
                )
                .correlate(None)
            )
            stmt = (
                select(SqlConversationMetadata.runner_id)
                .join(
                    SqlTask,
                    (SqlTask.workspace_id == SqlConversationMetadata.workspace_id)
                    & (SqlTask.conversation_id == SqlConversationMetadata.id),
                )
                .where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.state == RUNNING,
                    SqlConversationMetadata.runner_id.in_(host_runners),
                    or_(
                        SqlConversationMetadata.host_id == host_id,
                        SqlConversationMetadata.host_id.is_(None),
                    ),
                    SqlConversationMetadata.runner_id.is_not(None),
                )
                .distinct()
                .order_by(SqlConversationMetadata.runner_id)
            )
            return [runner_id for runner_id in session.scalars(stmt) if runner_id is not None]

    @staticmethod
    def _runner_binding(runner_id: str, host_id: str | None) -> ColumnElement[bool]:
        """Build the runner lease predicate evaluated by the task update."""
        stmt = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id == SqlTask.conversation_id,
            SqlConversationMetadata.runner_id == runner_id,
        )
        if host_id is not None:
            host_runners = (
                select(SqlConversationMetadata.runner_id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.host_id == host_id,
                )
                .correlate(None)
            )
            stmt = stmt.where(
                SqlConversationMetadata.runner_id.in_(host_runners),
                or_(
                    SqlConversationMetadata.host_id == host_id,
                    SqlConversationMetadata.host_id.is_(None),
                ),
            )
        return stmt.exists()

    def _fence_platform_observation(self, session: Session, row: SqlTask, runner_id: str) -> None:
        """Lock the task and its runner lease before appending observed evidence.

        Both conditional writes are deliberate no-ops.  They turn the
        runner-binding read into a fence: a task handover must wait on the
        task row and a runner handover must wait on the conversation metadata
        row until the check commits.  If either handover won first, the
        matching ``UPDATE`` affects no row and the old runner is refused.
        """
        task_fenced = session.scalar(
            update(SqlTask)
            .where(
                SqlTask.workspace_id == current_workspace_id(),
                SqlTask.id == row.id,
                SqlTask.conversation_id == row.conversation_id,
                SqlTask.closed_at.is_(None),
                self._runner_binding(runner_id, None),
            )
            .values(updated_at=SqlTask.updated_at)
            .returning(SqlTask.id)
            .execution_options(synchronize_session=False)
        )
        if task_fenced is None:
            raise TaskRefusal(
                (PLATFORM_OBSERVATION_RUNNER_REQUIRED,),
                "Platform observation requires the task's bound runner",
            )
        lease_fenced = session.scalar(
            update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == row.conversation_id,
                SqlConversationMetadata.runner_id == runner_id,
            )
            .values(runner_last_seen=SqlConversationMetadata.runner_last_seen)
            .returning(SqlConversationMetadata.id)
            .execution_options(synchronize_session=False)
        )
        if lease_fenced is None:
            raise TaskRefusal(
                (PLATFORM_OBSERVATION_RUNNER_REQUIRED,),
                "Platform observation requires the task's bound runner",
            )

    def fail_running_tasks_for_runner(
        self,
        runner_id: str,
        *,
        reason_code: str,
        host_id: str | None = None,
        now: int | None = None,
    ) -> list[Task]:
        """Reconcile interrupted attempts whose runner lease still matches.

        A lost runner is not a verdict on the work. An attempt with budget
        left goes back to ``ready`` through the kernel's retry edge, so the
        next ``task_check`` resumes it on a fresh attempt; only a task whose
        budget is spent closes ``failed``. Selected children reconcile first;
        an exhausted parent blocked by open children, or an unresolved cycle,
        moves to ``waiting_external`` without closing over unfinished work.

        For open tasks the interruption is written into the check log as a
        ``not_evaluated`` / ``platform_observed`` entry naming the reason and
        the runner, so a later reader can tell "interrupted" from "never
        checked" without consulting server logs. Closed tasks retain the
        interruption cause in their terminal reason.
        """
        if reason_code not in {"runner_exited", "host_reported_dead", "host_reported_unknown"}:
            raise ValueError("Runner reconciliation requires an authoritative death reason")
        binding = self._runner_binding(runner_id, host_id)
        changed: list[Task] = []
        with self._session("reconcile_runner_tasks") as session:
            rows = session.scalars(
                select(SqlTask).where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.state == RUNNING,
                    binding,
                )
            ).all()
        ordered, unresolved = _partition_child_first_rows(rows)
        unresolved_ids = {row.id for row in unresolved}
        for row in (*ordered, *unresolved):
            budget_left = row.attempts < row.max_attempts
            blocked = row.id in unresolved_ids
            try:
                # Keep the selected attempt snapshot for CAS, but commit each
                # task independently so a blocked component cannot undo peers.
                with self._session("reconcile_runner_task") as session:
                    session.add(row)
                    target = WAITING_EXTERNAL if blocked else READY if budget_left else FAILED
                    try:
                        task = self._transition_row(
                            session,
                            row,
                            target,
                            terminal_reason=None
                            if target != FAILED
                            else f"{reason_code}: {runner_id}"[:256],
                            now=now,
                            binding=binding,
                        )
                    except TaskRefusal as error:
                        if target != FAILED or error.reason_codes != ("CHILD_TASKS_OPEN",):
                            raise
                        blocked = True
                        task = self._transition_row(
                            session,
                            row,
                            WAITING_EXTERNAL,
                            terminal_reason=None,
                            now=now,
                            binding=binding,
                        )
            except TaskRefusal as error:
                if error.reason_codes != (TRANSITION_CONCURRENT_UPDATE,):
                    raise
                continue
            changed.append(task)
            # Best-effort evidence of the interruption; the state change above
            # is already committed and must not be undone by a logging failure.
            try:
                self.record_check(
                    task.id,
                    outcome=CHECK_NOT_EVALUATED,
                    provenance=PROVENANCE_PLATFORM_OBSERVED,
                    detail={
                        "interrupted": reason_code,
                        "runner_id": runner_id,
                        "attempt": task.attempts,
                        "resumable": task.state == READY,
                        **({"blocked_by": "CHILD_TASKS_OPEN"} if blocked else {}),
                    },
                    now=now,
                )
            except TaskRefusal as error:
                if error.reason_codes not in {
                    (TRANSITION_TERMINAL_IMMUTABLE,),
                    (SEQUENCE_CONTENTION,),
                }:
                    raise
            except KeyError:
                continue
        return changed

    def abandon_running_tasks_for_session(
        self,
        session_id: str,
        *,
        expected_runner_id: str | None,
        reason_code: str = "emergency_stop",
    ) -> list[Task]:
        """Atomically abandon stopped work while its captured session lease holds."""
        if reason_code != "emergency_stop":
            raise ValueError("Session reconciliation requires an emergency stop reason")
        expected_binding = (
            SqlConversationMetadata.runner_id.is_(None)
            if expected_runner_id is None
            else SqlConversationMetadata.runner_id == expected_runner_id
        )
        conversation = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id == session_id,
            expected_binding,
        )
        binding = conversation.where(
            SqlConversationMetadata.id == SqlTask.conversation_id
        ).exists()
        with self._session("abandon_emergency_stopped_session_tasks") as session:
            if session.scalar(conversation) is None:
                raise TaskRefusal(
                    (TRANSITION_CONCURRENT_UPDATE,),
                    "Stopped session binding changed or is missing",
                )
            rows = session.scalars(
                select(SqlTask).where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.conversation_id == session_id,
                    # A stop closes paused attempts too: a waiting Task
                    # belongs to the stopped session as much as a running one.
                    SqlTask.state.in_((RUNNING, *WAITING_STATES)),
                )
            ).all()
            return [
                self._transition_row(
                    session,
                    row,
                    ABANDONED,
                    terminal_reason=reason_code,
                    now=None,
                    binding=binding,
                )
                # Ordering is not admission: each transition still checks all
                # durable children and the captured binding in this transaction.
                for row in _child_first_rows(rows)
            ]

    def abandon_cancelled_attempt(
        self, task_id: str, *, conversation_id: str, attempts: int, runner_id: str
    ) -> Task | None:
        """CAS the exact child attempt after its owning runner confirms cancellation."""
        binding = self._runner_binding(runner_id, None)
        with self._session("abandon_cancelled_child_attempt") as session:
            row = session.scalar(
                select(SqlTask).where(
                    SqlTask.workspace_id == current_workspace_id(),
                    SqlTask.id == task_id,
                    SqlTask.conversation_id == conversation_id,
                    SqlTask.state == RUNNING,
                    SqlTask.attempts == attempts,
                    binding,
                )
            )
            if row is None:
                return None
            try:
                return self._transition_row(
                    session,
                    row,
                    ABANDONED,
                    terminal_reason="subagent_cancelled",
                    now=None,
                    binding=binding,
                )
            except TaskRefusal as error:
                if error.reason_codes != (TRANSITION_CONCURRENT_UPDATE,):
                    raise
                return None

    def set_acceptance(
        self,
        task_id: str,
        *,
        acceptance_kind: str,
        acceptance_spec: Mapping[str, Any],
        now: int | None = None,
    ) -> Task:
        """Re-declare a draft task's criterion. See base class for contract."""
        with self._session("update_task_acceptance") as session:
            row = self._require_row(session, task_id)
            if row.state != DRAFT:
                raise TaskRefusal(
                    (TRANSITION_NOT_ALLOWED,),
                    "A task's acceptance criterion is fixed once it leaves draft",
                )
            validation = validate_acceptance(acceptance_kind, acceptance_spec)
            if not validation.valid:
                raise TaskRefusal(validation.reason_codes, "Acceptance criterion is not usable")
            row.acceptance_kind = acceptance_kind
            row.acceptance_spec = json.dumps(dict(acceptance_spec), sort_keys=True)
            row.updated_at = _now(now)
            return _task_to_entity(row)

    def bind_conversation(
        self, task_id: str, conversation_id: str | None, *, now: int | None = None
    ) -> Task:
        """Point an open task at a session. See base class for contract."""
        with self._session("update_task_conversation") as session:
            row = self._require_row(session, task_id)
            if row.closed_at is not None:
                raise TaskRefusal(
                    (TRANSITION_TERMINAL_IMMUTABLE,),
                    "A closed task cannot be rebound to a session",
                )
            row.conversation_id = conversation_id
            row.updated_at = _now(now)
            return _task_to_entity(row)

    def transition(
        self,
        task_id: str,
        target_state: str,
        *,
        terminal_reason: str | None = None,
        now: int | None = None,
    ) -> Task:
        """Apply one lifecycle change, or refuse it. See base class for contract."""
        with self._session("update_task_state") as session:
            row = self._require_row(session, task_id)
            return self._transition_row(
                session,
                row,
                target_state,
                terminal_reason=terminal_reason,
                now=now,
            )

    def transition_recovery(
        self,
        task_id: str,
        target_state: str,
        *,
        runner_id: str,
        expected_attempt: int,
        check_id: str | None = None,
    ) -> Task:
        from omnigent.task_metrics.recovery import classify_recovery

        with self._session("recover_task_state") as session:
            row = self._require_row(session, task_id)
            self._fence_platform_observation(session, row, runner_id)
            if row.attempts != expected_attempt or row.acceptance_kind != "artifact":
                raise TaskRefusal((TRANSITION_NOT_ALLOWED,), "Recovery snapshot changed")
            latest = session.scalar(
                select(SqlTaskAcceptanceCheck)
                .where(
                    SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                    SqlTaskAcceptanceCheck.task_id == task_id,
                )
                .order_by(SqlTaskAcceptanceCheck.seq.desc())
                .limit(1)
            )
            if target_state == RUNNING:
                candidate = classify_recovery(
                    _task_to_entity(row),
                    [] if latest is None else [_check_to_entity(latest)],
                )
                if row.state != READY or candidate.action != "resume_check":
                    raise TaskRefusal((TRANSITION_NOT_ALLOWED,), "Recovery not admitted")
            elif target_state == SUCCEEDED:
                if (
                    row.state != RUNNING
                    or latest is None
                    or latest.id != check_id
                    or latest.attempt != expected_attempt
                    or latest.outcome != CHECK_PASSED
                    or latest.provenance != PROVENANCE_PLATFORM_OBSERVED
                ):
                    raise TaskRefusal((TRANSITION_NOT_ALLOWED,), "Recovery check changed")
            else:
                raise TaskRefusal((TRANSITION_NOT_ALLOWED,), "Invalid recovery transition")
            return self._transition_row(
                session,
                row,
                target_state,
                now=None,
                terminal_reason="recovered_by_artifact_observation"
                if target_state == SUCCEEDED
                else None,
                binding=self._runner_binding(runner_id, None),
            )

    def _transition_row(
        self,
        session: Session,
        row: SqlTask,
        target_state: str,
        *,
        terminal_reason: str | None,
        now: int | None,
        binding: ColumnElement[bool] | None = None,
    ) -> Task:
        """Evaluate and compare-and-swap one attempt without reviving terminals."""
        if target_state == SUCCEEDED and row.conversation_id:
            from omnigent.runner.model_selection import model_selection_refusal

            session.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == row.conversation_id,
                )
                .values(updated_at=SqlConversation.updated_at)
            )
            conversation = session.get(
                SqlConversation, (current_workspace_id(), row.conversation_id)
            )
            selection = json.loads(conversation.session_overrides or "{}") if conversation else {}
            refusal = model_selection_refusal(
                selection.get("model_override"),
                selection.get("reported_model"),
                selection.get("model_selection_source"),
            )
            if refusal:
                raise TaskRefusal(
                    (refusal,),
                    "Selected model requires a matching observed identity",
                    details=(json.dumps(selection, sort_keys=True),),
                )
        # A later failed check invalidates an earlier pass on the same attempt.
        passing = session.scalar(
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == row.id,
            )
            .order_by(SqlTaskAcceptanceCheck.attempt.desc(), SqlTaskAcceptanceCheck.seq.desc())
            .limit(1)
        )
        decision = evaluate_task_transition(
            TaskTransitionRequest(
                current_state=row.state,
                target_state=target_state,
                acceptance_kind=row.acceptance_kind,
                acceptance_spec=json.loads(row.acceptance_spec),
                attempts=row.attempts,
                max_attempts=row.max_attempts,
                terminal_reason=terminal_reason,
                latest_passing_check=None
                if passing is None
                else AcceptanceCheckFact(
                    attempt=passing.attempt,
                    outcome=passing.outcome,
                    provenance=passing.provenance,
                ),
            )
        )
        if not decision.allowed:
            # Refuse before any attribute is touched, so the managed
            # session commits nothing.
            raise TaskRefusal(
                decision.reason_codes,
                f"Refused {row.state} -> {target_state}",
                decision.details,
            )
        stamp = _now(now)
        values: dict[str, Any] = {
            "state": target_state,
            "attempts": decision.next_attempts,
            "updated_at": stamp,
        }
        from omnigent.stores.task_store.dag_binding import bind_task_transition

        values["parent_task_id"] = bind_task_transition(session, row, target_state)
        if decision.closes_task:
            values.update(terminal_reason=terminal_reason, closed_at=stamp)
        stmt = update(SqlTask).where(
            SqlTask.workspace_id == current_workspace_id(),
            SqlTask.id == row.id,
            SqlTask.state == row.state,
            SqlTask.attempts == row.attempts,
            SqlTask.conversation_id == row.conversation_id,
            SqlTask.closed_at.is_(None),
        )
        if binding is not None:
            stmt = stmt.where(binding)
        updated = session.scalar(
            stmt.values(**values)
            .returning(SqlTask.id)
            .execution_options(synchronize_session=False)
        )
        if updated is None:
            raise TaskRefusal((TRANSITION_CONCURRENT_UPDATE,), "Task changed during transition")
        session.refresh(row)
        return _task_to_entity(row)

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
        """Append one acceptance-check result. See base class for contract."""
        if outcome not in CHECK_OUTCOMES or provenance not in PROVENANCE_TIERS:
            raise TaskRefusal(
                (VALUE_NOT_RECOGNIZED,),
                "Unknown acceptance-check outcome or provenance tier",
            )
        # A lost race on the per-task sequence hits the unique
        # constraint; re-reading the tail and retrying is cheaper than
        # locking the task row for every append.
        for _ in range(_SEQ_RETRIES):
            try:
                return self._append_check(
                    task_id,
                    outcome=outcome,
                    provenance=provenance,
                    detail=detail,
                    evidence=evidence,
                    created_by=created_by,
                    now=now,
                )
            except IntegrityError:
                continue
        raise TaskRefusal(
            (SEQUENCE_CONTENTION,),
            "Could not append the check: the task's check log is under contention",
        )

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
        """Append an observed check after fencing it to the current runner lease."""
        if outcome not in CHECK_OUTCOMES:
            raise TaskRefusal((VALUE_NOT_RECOGNIZED,), "Unknown acceptance-check outcome")
        for _ in range(_SEQ_RETRIES):
            try:
                return self._append_check(
                    task_id,
                    outcome=outcome,
                    provenance=PROVENANCE_PLATFORM_OBSERVED,
                    detail=detail,
                    evidence=evidence,
                    created_by=created_by,
                    now=now,
                    runner_id=runner_id,
                )
            except IntegrityError:
                continue
        raise TaskRefusal(
            (SEQUENCE_CONTENTION,),
            "Could not append the check: the task's check log is under contention",
        )

    def _append_check(
        self,
        task_id: str,
        *,
        outcome: str,
        provenance: str,
        detail: Mapping[str, Any] | None,
        evidence: str | None,
        created_by: str | None,
        now: int | None,
        runner_id: str | None = None,
    ) -> TaskAcceptanceCheck:
        """Append one check, claiming the next sequence number.

        :param task_id: The task the check was performed for.
        :param outcome: A validated check outcome.
        :param provenance: A validated provenance tier.
        :param detail: Kind-specific facts.
        :param evidence: Where the outcome can be re-read.
        :param created_by: Attribution for the recording user.
        :param now: Unix timestamp (seconds), or ``None`` for the clock.
        :returns: The persisted check.
        :raises KeyError: When the task does not exist.
        :raises TaskRefusal: When the task is already closed.
        :raises IntegrityError: When another writer claimed the same
            sequence number first.
        """
        with self._session("insert_task_acceptance_check") as session:
            row = self._require_row(session, task_id)
            if runner_id is not None:
                self._fence_platform_observation(session, row, runner_id)
            if row.closed_at is not None:
                raise TaskRefusal(
                    (TRANSITION_TERMINAL_IMMUTABLE,),
                    "A closed task does not accept further checks",
                )
            highest = session.execute(
                select(func.max(SqlTaskAcceptanceCheck.seq)).where(
                    SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                    SqlTaskAcceptanceCheck.task_id == task_id,
                )
            ).scalar()
            check = TaskAcceptanceCheck(
                id=uuid.uuid4().hex,
                task_id=task_id,
                seq=(highest or 0) + 1,
                # Stamped from the task, not the caller: this is what
                # makes a stale attempt unusable for closing work.
                attempt=row.attempts,
                kind=row.acceptance_kind,
                outcome=outcome,
                provenance=provenance,
                detail=detail or {},
                evidence=evidence,
                created_at=_now(now),
                created_by=created_by,
            )
            session.add(
                SqlTaskAcceptanceCheck(
                    task_id=check.task_id,
                    id=check.id,
                    seq=check.seq,
                    attempt=check.attempt,
                    kind=check.kind,
                    outcome=check.outcome,
                    provenance=check.provenance,
                    detail=json.dumps(dict(check.detail), sort_keys=True),
                    evidence=check.evidence,
                    created_at=check.created_at,
                    created_by=check.created_by,
                )
            )
            return check

    def reconcile_tasks(self, *, expected=None, dry_run=True, actor=None, now=None):
        from omnigent.stores.task_store.reconciliation import reconcile_tasks

        return reconcile_tasks(self, expected=expected, dry_run=dry_run, actor=actor, now=now)

    def list_checks(self, task_id: str) -> list[TaskAcceptanceCheck]:
        """Return every check for a task. See base class for contract."""
        stmt = (
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == task_id,
            )
            # Insertion order, which the seconds-granular clock cannot
            # express: two checks in one second must still read in the
            # order they were recorded.
            .order_by(SqlTaskAcceptanceCheck.seq)
        )
        with self._session("list_task_acceptance_checks") as session:
            return [_check_to_entity(row) for row in session.execute(stmt).scalars().all()]

    def backlog_metrics(self, *, now: int, stalled_after_s: int) -> dict[str, Any]:
        """Count all open work without applying the throughput window or limit."""
        from omnigent.stores.task_store.backlog import read_backlog

        with self._session("task_backlog_metrics") as session:
            return read_backlog(session, now=now, stalled_after_s=stalled_after_s)

    def outcomes(
        self,
        *,
        since: int | None = None,
        until: int | None = None,
        limit: int = 10_000,
    ) -> list[TaskOutcome]:
        """Return completion facts for a window. See base class for contract."""
        stmt = select(SqlTask).where(SqlTask.workspace_id == current_workspace_id())
        if since is not None:
            stmt = stmt.where(SqlTask.created_at >= since)
        if until is not None:
            stmt = stmt.where(SqlTask.created_at < until)
        stmt = stmt.order_by(SqlTask.created_at.desc(), SqlTask.id.desc()).limit(limit)

        with self._session("list_task_outcomes") as session:
            rows = list(session.execute(stmt).scalars().all())
            succeeded_ids = [row.id for row in rows if row.state == SUCCEEDED]
            # One extra query for every success in the window, rather than
            # one per task: the closing tier is the only fact that does not
            # live on the task row.
            closing: dict[str, str] = {}
            if succeeded_ids:
                checks = session.execute(
                    select(SqlTaskAcceptanceCheck)
                    .where(
                        SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                        SqlTaskAcceptanceCheck.task_id.in_(succeeded_ids),
                        SqlTaskAcceptanceCheck.outcome == CHECK_PASSED,
                    )
                    .order_by(SqlTaskAcceptanceCheck.attempt, SqlTaskAcceptanceCheck.seq)
                ).scalars()
                attempts = {row.id: row.attempts for row in rows}
                for check in checks:
                    # Ordered ascending, so the last write for a task wins —
                    # and only a check on the attempt that closed it counts.
                    if check.attempt == attempts.get(check.task_id):
                        closing[check.task_id] = check.provenance
            # The same read for failures: whose failure it was lives in the
            # closing check's detail, so the metric can stop treating a
            # missing interpreter as the work's own RED.
            failure_classes = self._closing_failure_classes(session, rows)
            return [
                TaskOutcome(
                    task_id=row.id,
                    state=row.state,
                    acceptance_kind=row.acceptance_kind,
                    machine_checkable=validate_acceptance(
                        row.acceptance_kind, json.loads(row.acceptance_spec)
                    ).machine_checkable,
                    created_at=row.created_at,
                    closed_at=row.closed_at,
                    closing_provenance=closing.get(row.id),
                    terminal_reason=row.terminal_reason,
                    updated_at=row.updated_at,
                    failure_class=failure_classes.get(row.id),
                )
                for row in rows
            ]

    @staticmethod
    def _closing_failure_classes(session: Session, rows: list[SqlTask]) -> dict[str, str]:
        """Read the failure class off each failed task's closing check.

        :param session: The open read session.
        :param rows: The task rows of the window.
        :returns: Task id → class, for failed tasks whose last check on
            the closing attempt recorded one. A check written before the
            taxonomy existed simply has no entry.
        """
        failed_ids = [row.id for row in rows if row.state == FAILED]
        if not failed_ids:
            return {}
        attempts = {row.id: row.attempts for row in rows}
        classes: dict[str, str] = {}
        checks = session.execute(
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id.in_(failed_ids),
                SqlTaskAcceptanceCheck.outcome == CHECK_FAILED,
            )
            .order_by(SqlTaskAcceptanceCheck.attempt, SqlTaskAcceptanceCheck.seq)
        ).scalars()
        for check in checks:
            if check.attempt != attempts.get(check.task_id):
                continue
            try:
                detail = json.loads(check.detail)
            except (TypeError, ValueError):
                continue
            recorded = detail.get("failure_class") if isinstance(detail, dict) else None
            if isinstance(recorded, dict) and isinstance(recorded.get("class"), str):
                classes[check.task_id] = recorded["class"]
        return classes

    def latest_passing_check(self, task_id: str) -> TaskAcceptanceCheck | None:
        """Return the newest passing check. See base class for contract."""
        with self._session("select_latest_passing_task_check") as session:
            row = self._latest_passing_row(session, task_id)
            return None if row is None else _check_to_entity(row)
