"""
FS-TASK-ENTITY-01 — the pure task-lifecycle evaluator.

A task is the unit of work this platform is asked to complete, and the
only thing that can answer "did it work?". A conversation cannot: a
session ends when its transport ends, not when the work is done, and
the conversation store carries no verdict for it at all. This module is
the deciding half of the task vertical — the state machine and the
acceptance rules — kept pure so the same decision can be made inside a
store transaction, replayed from a stored row, or checked offline
without a server.

Upstream shipped a ``tasks`` table once and dropped it in migration
``b9c1d2e3f4a5``, stating the reason plainly: nothing ever called
``task_store.create()``. A table with no decision behind it earns that
outcome. The rules therefore live here, and
:class:`~omnigent.stores.task_store.TaskStore` is required to route
every transition through them rather than writing a state column
directly.

Two refusals define the vertical:

- **A task cannot become runnable without a well-formed acceptance
  criterion.** Declaring a goal is not declaring what "done" means. Of
  207 verifications recorded by this project's previous platform, 65
  closed as ``not_automatable`` — a third of the work had no checkable
  definition of success, and that absence only became visible after the
  fact. Here the criterion is a required field and its absence is a
  refusal at the door.
- **A task cannot reach** :data:`SUCCEEDED` **without a recorded
  acceptance check that passed on the current attempt.** Success is a
  fact about evidence, not a state a caller may assert.

What this module deliberately does not do: run anything. It evaluates
declarations and transitions. Executing a ``command`` criterion, hashing
an ``artifact``, or asking a ``judge`` belongs to a caller that owns a
sandbox and a provenance trail; the outcome comes back here only as a
recorded :class:`AcceptanceCheckFact`.

Provenance
----------

Every acceptance check carries the tier of what produced it —
:data:`PROVENANCE_PLATFORM_OBSERVED`, :data:`PROVENANCE_HUMAN_ATTESTED`,
or :data:`PROVENANCE_AGENT_REPORTED`. The tier is recorded rather than
enforced (beyond manual acceptance, below) because a fabricated tool
result is indistinguishable from a real one at this layer. Recording it
keeps "closed on an observation" and "closed on an assertion" countable
apart instead of collapsing into one success number.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# ── States ───────────────────────────────────────────────────────────

#: Declared but not yet runnable. The only state in which the acceptance
#: criterion may still be changed.
DRAFT = "draft"
#: Acceptance criterion is well-formed; the task may be started.
READY = "ready"
#: An attempt is in flight.
RUNNING = "running"
#: The attempt is paused on something outside the worker's control — a
#: dependency another person or system must deliver, a price, an access
#: grant — and resumes on the SAME attempt once it arrives. Before this
#: state existed a blocked check left the Task ``running`` while the
#: session sat idle (WHOCPA, 2026-09-15: final check BLOCKED, Task still
#: running), so the record lied about what the platform was doing.
WAITING_EXTERNAL = "waiting_external"
#: The attempt is paused on a human approval the platform itself asked for
#: (a policy ASK on the acceptance command, a gated deploy). Same
#: same-attempt resumption rule as :data:`WAITING_EXTERNAL`.
WAITING_APPROVAL = "waiting_approval"
#: Closed with a passing acceptance check on the attempt that closed it.
SUCCEEDED = "succeeded"
#: Closed without passing acceptance, with a recorded reason.
FAILED = "failed"
#: Closed without being attempted to completion, with a recorded reason.
ABANDONED = "abandoned"

#: The paused states. Both keep ``attempts`` frozen: leaving them for
#: :data:`RUNNING` is a resumption, not a new attempt.
WAITING_STATES: tuple[str, ...] = (WAITING_EXTERNAL, WAITING_APPROVAL)

STATES: tuple[str, ...] = (
    DRAFT,
    READY,
    RUNNING,
    WAITING_EXTERNAL,
    WAITING_APPROVAL,
    SUCCEEDED,
    FAILED,
    ABANDONED,
)

#: States that close a task. A closed task carries a verdict and a
#: ``terminal_reason``; nothing transitions out of one. This is the set
#: a completion metric counts over — the signal that did not exist in
#: the conversation store at all.
TERMINAL_STATES: tuple[str, ...] = (SUCCEEDED, FAILED, ABANDONED)

#: Every state that is not terminal — what ``task_list scope=open`` and the
#: backlog metric enumerate. A waiting task is open work, not lost work.
OPEN_STATES: tuple[str, ...] = (DRAFT, READY, RUNNING, WAITING_EXTERNAL, WAITING_APPROVAL)

# Allowed edges. ``running -> ready`` is the retry edge and is gated
# separately on the attempt budget; ``running -> failed`` is what an
# exhausted budget leaves. ``running -> waiting_* -> running`` is a pause
# and its resumption: no budget is spent on either side, and a paused
# attempt may only be dropped (``abandoned``), never scored ``failed``
# without first resuming — a failure is a fact about an attempt that ran.
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    DRAFT: frozenset({READY, ABANDONED}),
    READY: frozenset({RUNNING, ABANDONED}),
    RUNNING: frozenset({SUCCEEDED, FAILED, READY, ABANDONED, WAITING_EXTERNAL, WAITING_APPROVAL}),
    WAITING_EXTERNAL: frozenset({RUNNING, ABANDONED}),
    WAITING_APPROVAL: frozenset({RUNNING, ABANDONED}),
    SUCCEEDED: frozenset(),
    FAILED: frozenset(),
    ABANDONED: frozenset(),
}

# ── Acceptance criterion kinds ───────────────────────────────────────

#: Run a command; the criterion passes on an expected exit code.
ACCEPTANCE_COMMAND = "command"
#: An artifact must exist, and optionally match a digest and minimum size.
ACCEPTANCE_ARTIFACT = "artifact"
#: Another agent answers a stated question with a required verdict.
ACCEPTANCE_JUDGE = "judge"
#: A human decides. Honest, and deliberately not machine-checkable —
#: recorded as such so it can be counted, not hidden as a missing field.
ACCEPTANCE_MANUAL = "manual"
#: A deployment, proven as one transaction: the declared revision is
#: actually running, the container is healthy, the external route answers
#: and an end-to-end smoke passes — with a rollback when any of that
#: fails. See :mod:`omnigent.orchestration.deployment_transaction` for why
#: a deploy command's exit code is not a verdict.
ACCEPTANCE_DEPLOYMENT = "deployment"

ACCEPTANCE_KINDS: tuple[str, ...] = (
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_JUDGE,
    ACCEPTANCE_MANUAL,
    ACCEPTANCE_DEPLOYMENT,
)

#: Kinds a machine can decide without a human in the loop.
MACHINE_CHECKABLE_KINDS: tuple[str, ...] = (
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_JUDGE,
    ACCEPTANCE_DEPLOYMENT,
)

# ── Acceptance check outcomes and provenance tiers ───────────────────

CHECK_PASSED = "passed"
CHECK_FAILED = "failed"
CHECK_NOT_EVALUATED = "not_evaluated"
#: The criterion could not be evaluated because the attempt is waiting on
#: something outside the worker's control (see
#: :mod:`omnigent.orchestration.task_blocking`). Never a pass, never a
#: failure, spends no attempt; the task moves to a waiting state instead.
CHECK_BLOCKED = "blocked"

CHECK_OUTCOMES: tuple[str, ...] = (CHECK_PASSED, CHECK_FAILED, CHECK_NOT_EVALUATED, CHECK_BLOCKED)

#: The platform ran or read the thing itself.
PROVENANCE_PLATFORM_OBSERVED = "platform_observed"
#: A human stated the outcome under their own identity.
PROVENANCE_HUMAN_ATTESTED = "human_attested"
#: An agent reported the outcome. Unverifiable at this layer.
PROVENANCE_AGENT_REPORTED = "agent_reported"

PROVENANCE_TIERS: tuple[str, ...] = (
    PROVENANCE_PLATFORM_OBSERVED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_AGENT_REPORTED,
)

# ── Reason codes ─────────────────────────────────────────────────────

# Acceptance-criterion shape.
ACCEPTANCE_KIND_UNKNOWN = "ACCEPTANCE_KIND_UNKNOWN"
ACCEPTANCE_SPEC_NOT_MAPPING = "ACCEPTANCE_SPEC_NOT_MAPPING"
ACCEPTANCE_FIELD_MISSING = "ACCEPTANCE_FIELD_MISSING"
ACCEPTANCE_FIELD_EMPTY = "ACCEPTANCE_FIELD_EMPTY"
ACCEPTANCE_FIELD_TYPE = "ACCEPTANCE_FIELD_TYPE"
ACCEPTANCE_FIELD_RANGE = "ACCEPTANCE_FIELD_RANGE"
ACCEPTANCE_DIGEST_MALFORMED = "ACCEPTANCE_DIGEST_MALFORMED"

# Transition legality.
TRANSITION_STATE_UNKNOWN = "TRANSITION_STATE_UNKNOWN"
TRANSITION_TERMINAL_IMMUTABLE = "TRANSITION_TERMINAL_IMMUTABLE"
TRANSITION_NOT_ALLOWED = "TRANSITION_NOT_ALLOWED"
TRANSITION_ACCEPTANCE_INVALID = "TRANSITION_ACCEPTANCE_INVALID"
TRANSITION_TERMINAL_REASON_MISSING = "TRANSITION_TERMINAL_REASON_MISSING"
TRANSITION_ATTEMPTS_EXHAUSTED = "TRANSITION_ATTEMPTS_EXHAUSTED"
TRANSITION_ACCEPTANCE_NOT_PASSED = "TRANSITION_ACCEPTANCE_NOT_PASSED"
TRANSITION_ACCEPTANCE_STALE_ATTEMPT = "TRANSITION_ACCEPTANCE_STALE_ATTEMPT"
TRANSITION_MANUAL_NEEDS_HUMAN = "TRANSITION_MANUAL_NEEDS_HUMAN"

# Deployment-criterion shape codes. Imported rather than restated so the
# canonical report order cannot drift from the rules that emit them; the
# dependency runs one way only (deployment_transaction imports nothing
# from here), so there is no cycle.
from omnigent.orchestration.deployment_transaction import (  # noqa: E402
    DEPLOY_COMMAND_MISSING,
    EXPECTED_SHA_MALFORMED,
    NO_PROOF_BEYOND_THE_DEPLOY,
    REVISION_PROBE_MISSING,
    ROUTE_URL_INVALID,
    SPEC_NOT_MAPPING,
    STEP_SPEC_INVALID,
    validate_deployment,
)

_DEPLOYMENT_REASON_CODES: tuple[str, ...] = (
    SPEC_NOT_MAPPING,
    DEPLOY_COMMAND_MISSING,
    EXPECTED_SHA_MALFORMED,
    REVISION_PROBE_MISSING,
    STEP_SPEC_INVALID,
    ROUTE_URL_INVALID,
    NO_PROOF_BEYOND_THE_DEPLOY,
)

#: Canonical report order. Every evaluator in this module emits codes
#: sorted by this sequence, so a decision's ``reason_codes`` is stable
#: regardless of the order the checks happened to run in.
REASON_CODE_ORDER: tuple[str, ...] = (
    ACCEPTANCE_KIND_UNKNOWN,
    ACCEPTANCE_SPEC_NOT_MAPPING,
    ACCEPTANCE_FIELD_MISSING,
    ACCEPTANCE_FIELD_EMPTY,
    ACCEPTANCE_FIELD_TYPE,
    ACCEPTANCE_FIELD_RANGE,
    ACCEPTANCE_DIGEST_MALFORMED,
    TRANSITION_STATE_UNKNOWN,
    TRANSITION_TERMINAL_IMMUTABLE,
    TRANSITION_NOT_ALLOWED,
    TRANSITION_ACCEPTANCE_INVALID,
    TRANSITION_TERMINAL_REASON_MISSING,
    TRANSITION_ATTEMPTS_EXHAUSTED,
    TRANSITION_ACCEPTANCE_NOT_PASSED,
    TRANSITION_ACCEPTANCE_STALE_ATTEMPT,
    TRANSITION_MANUAL_NEEDS_HUMAN,
    # A deployment criterion's own shape codes, defined next to the rules
    # that produce them in omnigent.orchestration.deployment_transaction.
    *_DEPLOYMENT_REASON_CODES,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: Upper bound for a criterion's own timeout, in seconds. A criterion
#: that may run for a day is not a check, it is another task.
MAX_TIMEOUT_SECONDS = 86_400


def _ordered(codes: set[str]) -> tuple[str, ...]:
    """Sort reason codes into :data:`REASON_CODE_ORDER`.

    :param codes: The codes gathered by an evaluator, in any order.
    :returns: The same codes as a tuple in canonical report order.
        Codes absent from the canonical order (which would be a
        programming error) sort last, alphabetically, rather than being
        dropped.
    """
    index = {code: position for position, code in enumerate(REASON_CODE_ORDER)}
    return tuple(sorted(codes, key=lambda code: (index.get(code, len(index)), code)))


# ── Acceptance criterion validation ──────────────────────────────────


@dataclass(frozen=True, slots=True)
class AcceptanceValidation:
    """The verdict on one acceptance criterion's shape.

    :param valid: ``True`` only when ``reason_codes`` is empty.
    :param reason_codes: Codes in :data:`REASON_CODE_ORDER`.
    :param machine_checkable: Whether the kind can be decided without a
        human. ``False`` for :data:`ACCEPTANCE_MANUAL` and for an
        unknown kind. Recorded so a completion metric can separate work
        closed by a check from work closed by a person.
    :param details: One human-readable line per problem, each naming the
        field it is about (``"command: required field is missing"``).
        The reason codes say what KIND of problem occurred; without the
        field name a caller cannot tell which of the spec's fields to
        fix, and the observed consequence was 25 identical retries of
        the same malformed criterion in 36 hours (2026-09-07).
    """

    valid: bool
    reason_codes: tuple[str, ...]
    machine_checkable: bool
    details: tuple[str, ...] = field(default=())


def _require_text(
    spec: Mapping[str, Any],
    key: str,
    codes: set[str],
    details: list[str] | None = None,
) -> None:
    """Require a non-empty string field, appending a code when it is not.

    :param spec: The criterion spec being validated.
    :param key: The field name to require.
    :param codes: Mutable set of reason codes to append to.
    :param details: Mutable list of field-naming lines to append to.
    """
    notes = details if details is not None else []
    if key not in spec:
        codes.add(ACCEPTANCE_FIELD_MISSING)
        notes.append(f"{key}: required field is missing")
        return
    value = spec[key]
    if not isinstance(value, str):
        codes.add(ACCEPTANCE_FIELD_TYPE)
        notes.append(f"{key}: must be a string, got {type(value).__name__}")
        return
    if not value.strip():
        codes.add(ACCEPTANCE_FIELD_EMPTY)
        notes.append(f"{key}: must not be empty")


def _optional_int(
    spec: Mapping[str, Any],
    key: str,
    codes: set[str],
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    details: list[str] | None = None,
) -> None:
    """Validate an optional integer field's type and range.

    ``bool`` is rejected: it is an ``int`` subclass in Python, and an
    exit code of ``True`` is a caller mistake worth reporting rather
    than silently coercing to ``1``.

    :param spec: The criterion spec being validated.
    :param key: The field name; absent is fine.
    :param codes: Mutable set of reason codes to append to.
    :param minimum: Inclusive lower bound, or ``None`` for unbounded.
    :param maximum: Inclusive upper bound, or ``None`` for unbounded.
    :param details: Mutable list of field-naming lines to append to.
    """
    notes = details if details is not None else []
    if key not in spec:
        return
    value = spec[key]
    if isinstance(value, bool) or not isinstance(value, int):
        codes.add(ACCEPTANCE_FIELD_TYPE)
        notes.append(f"{key}: must be an integer, got {type(value).__name__}")
        return
    if minimum is not None and value < minimum:
        codes.add(ACCEPTANCE_FIELD_RANGE)
        notes.append(f"{key}: must be at least {minimum}, got {value}")
    if maximum is not None and value > maximum:
        codes.add(ACCEPTANCE_FIELD_RANGE)
        notes.append(f"{key}: must be at most {maximum}, got {value}")


def validate_acceptance(kind: str | None, spec: Mapping[str, Any] | None) -> AcceptanceValidation:
    """Decide whether an acceptance criterion is well-formed.

    Shape only. A well-formed ``command`` criterion is not a promise
    that the command exists, that it is safe to run, or that running it
    is permitted here — those are the sandbox's and the policy layer's
    questions, asked when a check is actually performed.

    :param kind: One of :data:`ACCEPTANCE_KINDS`, or ``None`` when the
        task carries no criterion yet.
    :param spec: The kind-specific spec mapping, or ``None``.
    :returns: An :class:`AcceptanceValidation`. An unknown or missing
        kind is invalid and not machine-checkable.
    """
    codes: set[str] = set()
    details: list[str] = []
    if kind not in ACCEPTANCE_KINDS:
        return AcceptanceValidation(
            valid=False,
            reason_codes=(ACCEPTANCE_KIND_UNKNOWN,),
            machine_checkable=False,
            details=(f"kind: must be one of {', '.join(sorted(ACCEPTANCE_KINDS))}; got {kind!r}",),
        )
    machine_checkable = kind in MACHINE_CHECKABLE_KINDS
    if not isinstance(spec, Mapping):
        return AcceptanceValidation(
            valid=False,
            reason_codes=(ACCEPTANCE_SPEC_NOT_MAPPING,),
            machine_checkable=machine_checkable,
            details=(f"spec: must be an object; got {type(spec).__name__}",),
        )

    if kind == ACCEPTANCE_COMMAND:
        _require_text(spec, "command", codes, details)
        _optional_int(spec, "expected_exit_code", codes, minimum=0, maximum=255, details=details)
        _optional_int(
            spec,
            "timeout_seconds",
            codes,
            minimum=1,
            maximum=MAX_TIMEOUT_SECONDS,
            details=details,
        )
    elif kind == ACCEPTANCE_ARTIFACT:
        _require_text(spec, "path", codes, details)
        _optional_int(spec, "min_size_bytes", codes, minimum=0, details=details)
        digest = spec.get("sha256")
        if digest is not None:
            if not isinstance(digest, str):
                codes.add(ACCEPTANCE_FIELD_TYPE)
                details.append(f"sha256: must be a string, got {type(digest).__name__}")
            elif not _SHA256_RE.match(digest):
                codes.add(ACCEPTANCE_DIGEST_MALFORMED)
                details.append("sha256: must be 64 lowercase hex characters")
    elif kind == ACCEPTANCE_DEPLOYMENT:
        deployment = validate_deployment(spec)
        codes.update(deployment.reason_codes)
        details.extend(deployment.details)
    elif kind == ACCEPTANCE_JUDGE:
        _require_text(spec, "question", codes, details)
        _require_text(spec, "required_verdict", codes, details)
    else:  # ACCEPTANCE_MANUAL
        _require_text(spec, "instructions", codes, details)

    return AcceptanceValidation(
        valid=not codes,
        reason_codes=_ordered(codes),
        machine_checkable=machine_checkable,
        details=tuple(details),
    )


# ── Transition evaluation ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AcceptanceCheckFact:
    """The persisted facts about one acceptance check, as the gate reads them.

    Only what the transition rules need — the store passes the latest
    passing check, or ``None`` when the task has none.

    :param attempt: The attempt number the check was recorded against.
    :param outcome: One of :data:`CHECK_OUTCOMES`.
    :param provenance: One of :data:`PROVENANCE_TIERS`.
    """

    attempt: int
    outcome: str
    provenance: str


@dataclass(frozen=True, slots=True)
class TaskTransitionRequest:
    """One proposed state change, with everything the rules need to judge it.

    :param current_state: The task's persisted state.
    :param target_state: The state the caller is asking for.
    :param acceptance_kind: The task's acceptance kind, or ``None``.
    :param acceptance_spec: The task's acceptance spec, or ``None``.
    :param attempts: Attempts started so far.
    :param max_attempts: The attempt budget; ``attempts`` may not exceed it.
    :param terminal_reason: Caller-supplied reason, required when
        ``target_state`` is terminal.
    :param latest_passing_check: The most recent :data:`CHECK_PASSED`
        check on this task, or ``None`` when there is none.
    """

    current_state: str
    target_state: str
    acceptance_kind: str | None = None
    acceptance_spec: Mapping[str, Any] | None = None
    attempts: int = 0
    max_attempts: int = 1
    terminal_reason: str | None = None
    latest_passing_check: AcceptanceCheckFact | None = None


@dataclass(frozen=True, slots=True)
class TaskTransitionDecision:
    """The verdict on one proposed state change.

    :param allowed: ``True`` only when ``reason_codes`` is empty.
    :param reason_codes: Codes in :data:`REASON_CODE_ORDER`.
    :param next_attempts: The attempt counter the store must persist if
        the transition is applied. Equal to the request's ``attempts``
        except on the start edge, which consumes one attempt. Meaningless
        when ``allowed`` is ``False``.
    :param closes_task: Whether the target state closes the task, so the
        store knows to stamp ``closed_at``.
    :param details: Human-readable lines naming what exactly is wrong,
        carried from :func:`validate_acceptance`. Empty for refusals whose
        code already says everything (an exhausted budget, a disallowed
        edge).
    """

    allowed: bool
    reason_codes: tuple[str, ...] = field(default=())
    next_attempts: int = 0
    closes_task: bool = False
    details: tuple[str, ...] = field(default=())


def evaluate_task_transition(request: TaskTransitionRequest) -> TaskTransitionDecision:
    """Decide whether one state change may be applied, fail-closed.

    The rules, in the order a reader should think about them:

    1. Both states must be known, and a closed task never reopens.
    2. The edge must exist in the machine.
    3. Leaving :data:`DRAFT` for :data:`READY` requires a well-formed
       acceptance criterion — this is the refusal that makes "done"
       definable before work starts.
    4. Starting an attempt requires budget; when the budget is spent the
       only moves left are :data:`FAILED` and :data:`ABANDONED`, so an
       exhausted task cannot spin.
    5. :data:`SUCCEEDED` requires a passing acceptance check recorded on
       the current attempt. A check that passed on an earlier attempt
       does not carry over — the code changed underneath it.
    6. A :data:`ACCEPTANCE_MANUAL` task may only be closed as succeeded
       by a human-attested check; the machine cannot sign for a human.
    7. Every closing transition requires a non-empty reason.

    :param request: The proposed change and the facts around it.
    :returns: A :class:`TaskTransitionDecision`. Never raises for bad input:
        unknown states are reported as
        :data:`TRANSITION_STATE_UNKNOWN`.
    """
    codes: set[str] = set()
    current = request.current_state
    target = request.target_state

    if current not in STATES or target not in STATES:
        return TaskTransitionDecision(
            allowed=False,
            reason_codes=(TRANSITION_STATE_UNKNOWN,),
            next_attempts=request.attempts,
        )

    if current in TERMINAL_STATES:
        return TaskTransitionDecision(
            allowed=False,
            reason_codes=(TRANSITION_TERMINAL_IMMUTABLE,),
            next_attempts=request.attempts,
        )

    if target not in _ALLOWED_TRANSITIONS[current]:
        codes.add(TRANSITION_NOT_ALLOWED)

    starts_attempt = current == READY and target == RUNNING
    next_attempts = request.attempts + 1 if starts_attempt else request.attempts

    details: tuple[str, ...] = ()
    if target == READY and current == DRAFT:
        validation = validate_acceptance(request.acceptance_kind, request.acceptance_spec)
        if not validation.valid:
            codes.add(TRANSITION_ACCEPTANCE_INVALID)
            # Carry the validator's own verdict outward. Without it the
            # caller is told only that the criterion is invalid, which is
            # the one thing it already knows.
            codes.update(validation.reason_codes)
            details = validation.details

    if starts_attempt and request.attempts >= request.max_attempts:
        codes.add(TRANSITION_ATTEMPTS_EXHAUSTED)

    # The retry edge spends the same budget the start edge does: it only
    # exists to lead back to a start that must still be affordable.
    if current == RUNNING and target == READY and request.attempts >= request.max_attempts:
        codes.add(TRANSITION_ATTEMPTS_EXHAUSTED)

    if target == SUCCEEDED:
        check = request.latest_passing_check
        if check is None or check.outcome != CHECK_PASSED:
            codes.add(TRANSITION_ACCEPTANCE_NOT_PASSED)
        elif check.attempt != request.attempts:
            codes.add(TRANSITION_ACCEPTANCE_STALE_ATTEMPT)
        elif (
            request.acceptance_kind == ACCEPTANCE_MANUAL
            and check.provenance != PROVENANCE_HUMAN_ATTESTED
        ):
            codes.add(TRANSITION_MANUAL_NEEDS_HUMAN)

    closes_task = target in TERMINAL_STATES
    if closes_task and not (request.terminal_reason or "").strip():
        codes.add(TRANSITION_TERMINAL_REASON_MISSING)

    return TaskTransitionDecision(
        allowed=not codes,
        reason_codes=_ordered(codes),
        next_attempts=next_attempts,
        closes_task=closes_task,
        details=details,
    )
