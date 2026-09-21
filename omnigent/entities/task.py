"""
FS-TASK-ENTITY-01 ``Task`` — the durable unit of work, with a verdict.

The conversation store records what was said. It does not record what
was asked for, whether it was achieved, or why it stopped: every item in
a live store carries the same status value, so "did this work?" has no
answer to read. :class:`Task` is that missing record — declared before
the work starts, closed with a verdict and a reason, and outliving the
session that happened to run it.

Outliving the session is the point, not an accident of schema. A task
survives a restart, a compaction, a model swap, and a quota wall,
because the thing being tracked is the work, not the transport. So a
task references its session (``conversation_id``) instead of belonging
to it, and that reference may be rebound or absent.

:class:`TaskAcceptanceCheck` is the append-only evidence half: one row
per evaluation of the task's acceptance criterion, carrying the outcome
and the provenance tier of whoever produced it. A task reaches
``succeeded`` only when one of these passed on the current attempt — see
:func:`omnigent.orchestration.task_acceptance.evaluate_task_transition`,
which is where the rule is enforced.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.orchestration.task_acceptance import (
    TERMINAL_STATES,
    validate_acceptance,
)


@dataclass(frozen=True, slots=True)
class Task:
    """One declared unit of work and its lifecycle state.

    :param id: Task id, bare 32-char uuid4 hex.
    :param goal: What the task is asking for, in the requester's words.
        Not interpreted here; it is the human-readable subject of the
        verdict.
    :param acceptance_kind: One of
        :data:`~omnigent.orchestration.task_acceptance.ACCEPTANCE_KINDS`.
        Required from the moment the task leaves ``draft``.
    :param acceptance_spec: The kind-specific criterion, e.g.
        ``{"command": "pytest -q tests/foo", "expected_exit_code": 0}``.
    :param state: One of
        :data:`~omnigent.orchestration.task_acceptance.STATES`.
    :param attempts: Attempts started so far. Incremented by the
        ``ready -> running`` edge only.
    :param max_attempts: The attempt budget. Once spent, the task can
        only close; it cannot restart.
    :param conversation_id: The session currently carrying the work, or
        ``None`` when the task is not bound to one. A task is not owned
        by its session and may be rebound after a restart.
    :param parent_task_id: The task this one was decomposed from, or
        ``None`` for a root task.
    :param terminal_reason: Why the task closed. Non-empty on every
        state in
        :data:`~omnigent.orchestration.task_acceptance.TERMINAL_STATES`
        and ``None`` before that.
    :param created_at: Unix timestamp (seconds) when the task was declared.
    :param updated_at: Unix timestamp (seconds) of the last state change.
    :param closed_at: Unix timestamp (seconds) when the task reached a
        terminal state, or ``None`` while it is still open.
    :param created_by: Email of the declaring user, or ``None`` in
        single-user mode.
    """

    id: str
    goal: str
    acceptance_kind: str
    acceptance_spec: Mapping[str, Any]
    state: str
    attempts: int
    max_attempts: int
    conversation_id: str | None = None
    parent_task_id: str | None = None
    terminal_reason: str | None = None
    created_at: int = 0
    updated_at: int = 0
    closed_at: int | None = None
    created_by: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "acceptance_spec", dict(self.acceptance_spec))

    @property
    def is_closed(self) -> bool:
        """Whether the task has reached a terminal state.

        :returns: ``True`` when ``state`` is in
            :data:`~omnigent.orchestration.task_acceptance.TERMINAL_STATES`.
        """
        return self.state in TERMINAL_STATES

    @property
    def is_machine_checkable(self) -> bool:
        """Whether this task's criterion can be decided without a human.

        Reported per task so a completion metric can split work closed
        by a check from work closed by a person's word — the split that
        was invisible when a third of the previous platform's
        verifications closed as ``not_automatable``.

        :returns: ``True`` for a command, artifact, or judge criterion.
        """
        return validate_acceptance(self.acceptance_kind, self.acceptance_spec).machine_checkable


@dataclass(frozen=True, slots=True)
class TaskAcceptanceCheck:
    """One recorded evaluation of a task's acceptance criterion.

    Append-only: the store exposes no update and no delete, so a check
    that failed cannot be edited into one that passed.

    :param id: Check id, bare 32-char uuid4 hex.
    :param task_id: The task this check was recorded against.
    :param seq: Position in the task's check log, starting at 1. The
        clock is seconds-granular, so insertion order is carried by this
        counter rather than by ``created_at``.
    :param attempt: The task's ``attempts`` value at the time of the
        check. A check only closes the attempt it was recorded on.
    :param kind: The acceptance kind that was evaluated, copied from the
        task so the record stays readable if the task's criterion is
        later re-declared in a new task.
    :param outcome: One of
        :data:`~omnigent.orchestration.task_acceptance.CHECK_OUTCOMES`.
    :param provenance: One of
        :data:`~omnigent.orchestration.task_acceptance.PROVENANCE_TIERS`
        — who produced this outcome, recorded rather than trusted.
    :param detail: Kind-specific facts, e.g. ``{"exit_code": 0}`` for a
        command check or ``{"verdict": "APPROVE"}`` for a judge.
    :param evidence: A pointer to where the outcome can be re-read (log
        path, artifact digest, session id), or ``None``.
    :param created_at: Unix timestamp (seconds) when the check was recorded.
    :param created_by: Email of the recording user, or ``None`` in
        single-user mode. Required in practice for a human-attested
        check to mean anything.
    """

    id: str
    task_id: str
    seq: int
    attempt: int
    kind: str
    outcome: str
    provenance: str
    detail: Mapping[str, Any]
    evidence: str | None = None
    created_at: int = 0
    created_by: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", dict(self.detail))


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """One task reduced to what a completion metric needs.

    A read model, not a second source of truth: every field is derived
    from the task row and its acceptance checks. It exists so the metric
    can be computed with one query per window instead of paging every
    task and its check log.

    :param task_id: The task.
    :param state: Its lifecycle state at read time.
    :param acceptance_kind: The declared criterion kind.
    :param machine_checkable: Whether that kind can be decided without a
        human. Carried here so the metric never has to re-derive it.
    :param created_at: When the task was declared, in seconds.
    :param closed_at: When it closed, or ``None`` while still open.
    :param closing_provenance: The provenance tier of the passing check
        on the task's final attempt — what the success actually rests
        on. ``None`` for a task that is not succeeded, and for a
        succeeded task with no such check on record (which the metric
        reports rather than hides).
    :param terminal_reason: The reason recorded when the task closed, or
        ``None`` while open. Carried so the metric can tell a failure the
        platform caused (a lost runner) from one the work earned.
    :param updated_at: When the task last changed, in seconds, or
        ``None`` when the store did not record it. Carried so the metric
        can tell work in flight from work merely open: an open task that
        nothing has touched for hours is parked, not progressing.
    :param failure_class: For a failed task, whose failure its closing
        check recorded — one of
        :data:`~omnigent.orchestration.failure_taxonomy.FAILURE_CLASSES`.
        ``None`` for a task that did not fail, and for one whose closing
        check predates the taxonomy; the metric reports those as
        unclassified rather than folding them into the work's own
        failures.
    """

    task_id: str
    state: str
    acceptance_kind: str
    machine_checkable: bool
    created_at: int
    closed_at: int | None = None
    closing_provenance: str | None = None
    terminal_reason: str | None = None
    updated_at: int | None = None
    failure_class: str | None = None
