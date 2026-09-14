"""
Attachment layer that puts a governance kernel on the execution path.

Every other module in :mod:`omnigent.orchestration` is a pure decision
kernel: it takes a typed input and returns a frozen ``*Decision`` with an
``outcome`` and canonically ordered ``reason_codes``. Exactly one of them
(:mod:`~omnigent.orchestration.artifact_bound_delivery_gate`) is reached
from the runtime; the rest are only reachable through the
``python -m omnigent.orchestration.checker`` CLI, so they document
intent rather than constrain behaviour.

The reason is not a missing enforcement seam — the policy engine already
has one, at four sites. It is that every kernel needs a *bespoke* step to
gather its inputs, and that step is where wiring stalls. This module
removes the bespoke part: a kernel is attached by declaring, per keyword
argument, **where in the runtime event its input lives**. A kernel whose
inputs cannot be projected is not silently absent any more — it returns a
visible ``UNPROJECTABLE`` verdict naming the inputs the wiring slice still
owes it.

Concepts adapted from the OpenHands Software Agent SDK (MIT):
``SecurityAnalyzer`` / ``ConfirmationPolicy`` keep *assessment* and
*decision* apart; a risk ladder whose ``UNKNOWN`` is deliberately not
comparable; per-subscriber containment (an analyzer that raises escalates
its own verdict instead of taking the turn down); and batch semantics
where the strictest member decides the batch. The implementation here is
independent and written against this package's own decision shape.

Layering: this module stays pure. It imports no policy, server or runner
code — the policy adapter imports *it*.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

# ── The assessment ladder ────────────────────────────────────────

CLEAR = "CLEAR"
NOTICE = "NOTICE"
ELEVATED = "ELEVATED"
CRITICAL = "CRITICAL"

#: A kernel that could not be evaluated at all. Deliberately *not* a rung
#: on the ladder: ordering it would silently turn "we do not know" into
#: "we checked and it was fine".
UNASSESSED = "UNASSESSED"

_LADDER: dict[str, int] = {CLEAR: 0, NOTICE: 1, ELEVATED: 2, CRITICAL: 3}

# ── Gate actions ─────────────────────────────────────────────────

#: The three verdicts the policy engine understands.
GateAction = Literal["ALLOW", "ASK", "DENY"]

ACTION_ALLOW: GateAction = "ALLOW"
ACTION_ASK: GateAction = "ASK"
ACTION_DENY: GateAction = "DENY"

_ACTION_STRICTNESS: dict[str, int] = {ACTION_ALLOW: 0, ACTION_ASK: 1, ACTION_DENY: 2}

# ── Verdict statuses ─────────────────────────────────────────────

STATUS_ASSESSED = "ASSESSED"
STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"
STATUS_UNPROJECTABLE = "UNPROJECTABLE"
STATUS_KERNEL_FAILED = "KERNEL_FAILED"

# ── Reason codes owned by this layer ─────────────────────────────

#: The event did not carry every input the kernel needs.
UNPROJECTABLE_INPUT = "UNPROJECTABLE_INPUT"
#: The kernel raised. Kernels in this package are documented as total, so
#: this means the binding is feeding it something it never expected.
KERNEL_RAISED = "KERNEL_RAISED"
#: The kernel returned an outcome the binding does not map — usually the
#: kernel grew a case and the binding was not updated with it.
UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
#: The return value was not a decision (no ``outcome`` / ``reason_codes``).
MALFORMED_DECISION = "MALFORMED_DECISION"


def is_more_severe(left: str, right: str, *, reflexive: bool = True) -> bool:
    """
    Compare two rungs of the assessment ladder.

    :param left: The severity under test, e.g. :data:`CRITICAL`.
    :param right: The severity compared against, e.g. :data:`ELEVATED`.
    :param reflexive: When true (the default) a severity counts as at
        least as severe as itself, so a threshold check reads as
        "at or above".
    :returns: ``True`` when *left* is at least as severe as *right*.
    :raises ValueError: If either side is :data:`UNASSESSED` or is not a
        known severity. An unevaluated kernel has no position on the
        ladder, and callers must decide that case explicitly.
    """
    for value in (left, right):
        if value not in _LADDER:
            raise ValueError(
                f"{value!r} is not a comparable severity; expected one of {sorted(_LADDER)}",
            )
    if reflexive and left == right:
        return True
    return _LADDER[left] > _LADDER[right]


# ── Projection of kernel inputs out of a runtime event ───────────


@dataclass(frozen=True, slots=True)
class Projection:
    """
    The result of projecting a kernel's inputs out of one event.

    :param kwargs: The resolved keyword arguments, or ``None`` when any
        input was missing — a partial payload is never handed to a
        kernel.
    :param missing: Names of the keyword arguments the event could not
        supply, in declaration order, e.g. ``("target_labels",)``.
    """

    kwargs: Mapping[str, object] | None
    missing: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        """Whether every declared input was resolved."""
        return not self.missing


_MISSING = object()


def _resolve(path: str, event: Mapping[str, object]) -> object:
    """
    Walk a dotted path through nested mappings.

    A segment that leads into a non-mapping, an absent key, or a ``None``
    all mean "the event does not carry this", not an error: an event
    shape the binding does not fit is an ordinary runtime state, and the
    caller reports it as a named missing input.

    :param path: Dotted path, e.g. ``"data.arguments.target_labels"``.
    :param event: The runtime event mapping.
    :returns: The resolved value, or the private missing sentinel.
    """
    current: object = event
    for segment in path.split("."):
        if not isinstance(current, Mapping):
            return _MISSING
        if segment not in current:
            return _MISSING
        current = current[segment]
    return _MISSING if current is None else current


def project_inputs(
    inputs: Mapping[str, str],
    event: Mapping[str, object],
) -> Projection:
    """
    Resolve every declared kernel input out of one runtime event.

    :param inputs: Keyword-argument name → dotted event path, e.g.
        ``{"caller_labels": "context.labels"}``. Declaration order is
        preserved in :attr:`Projection.missing`.
    :param event: The runtime event mapping.
    :returns: A :class:`Projection`; ready only when every input
        resolved.
    """
    resolved: dict[str, object] = {}
    missing: list[str] = []
    for name, path in inputs.items():
        value = _resolve(path, event)
        if value is _MISSING:
            missing.append(name)
        else:
            resolved[name] = value
    if missing:
        return Projection(kwargs=None, missing=tuple(missing))
    return Projection(kwargs=resolved)


# ── Bindings and verdicts ────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class KernelVerdict:
    """
    What one attached kernel had to say about one event.

    :param kernel: The binding's name, e.g. ``"council_roster"``.
    :param status: One of the ``STATUS_*`` constants.
    :param severity: A ladder rung, or :data:`UNASSESSED` when the kernel
        could not be evaluated.
    :param outcome: The kernel's own outcome string, e.g. ``"DENIED"``;
        ``None`` when the kernel did not run.
    :param reason_codes: The kernel's reason codes in its own canonical
        order, or a single code owned by this layer.
    :param missing_inputs: Inputs the event could not supply. Non-empty
        exactly when *status* is :data:`STATUS_UNPROJECTABLE`.
    :param detail: Short diagnostic — currently the exception class name
        on a failed kernel. Never the exception message: that can carry
        the payload the kernel was judging.
    """

    kernel: str
    status: str
    severity: str
    outcome: str | None = None
    reason_codes: tuple[str, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class KernelBinding:
    """
    One attachment of a pure kernel to the runtime event stream.

    :param name: Stable identifier used to qualify reason codes, e.g.
        ``"council_roster"``.
    :param kernel: The pure decision function, called with the projected
        keyword arguments.
    :param inputs: Keyword-argument name → dotted event path.
    :param constants: Keyword arguments the event never carries because
        they are settings rather than facts, e.g. a threshold. Passed to
        the kernel unchanged; they may not shadow an input.
    :param severity_by_outcome: The kernel's outcome vocabulary mapped
        onto the ladder, e.g. ``{"ALLOWED": CLEAR, "DENIED": ELEVATED}``.
        An outcome missing from this mapping fails closed rather than
        passing unassessed.
    :param applies_to_tools: Tool names this binding judges. Empty means
        every event the policy sees. Matching is namespace-agnostic:
        ``"session_send"`` also matches
        ``"mcp__omnigent__session_send"``.
    :raises ValueError: If a mapped severity is unknown or is
        :data:`UNASSESSED` — the ladder is the binding's contract, and a
        binding may not declare a kernel result to be unevaluated — or if
        a constant shadows a projected input, which would silently decide
        which of the two the kernel sees.
    """

    name: str
    kernel: Callable[..., object]
    inputs: Mapping[str, str] = field(default_factory=dict)
    constants: Mapping[str, object] = field(default_factory=dict)
    severity_by_outcome: Mapping[str, str] = field(default_factory=dict)
    applies_to_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for outcome, severity in self.severity_by_outcome.items():
            if severity not in _LADDER:
                raise ValueError(
                    f"KernelBinding {self.name!r} maps outcome {outcome!r} to "
                    f"{severity!r}, which is not a comparable severity; "
                    f"expected one of {sorted(_LADDER)}",
                )
        shadowed = sorted(set(self.constants) & set(self.inputs))
        if shadowed:
            raise ValueError(
                f"KernelBinding {self.name!r}: constant(s) {shadowed} also appear "
                f"in inputs; a keyword argument has one source",
            )
        object.__setattr__(self, "inputs", dict(self.inputs))
        object.__setattr__(self, "constants", dict(self.constants))
        object.__setattr__(self, "severity_by_outcome", dict(self.severity_by_outcome))
        object.__setattr__(self, "applies_to_tools", tuple(self.applies_to_tools))

    def applies(self, event: Mapping[str, object]) -> bool:
        """
        Whether this binding judges *event*.

        :param event: The runtime event mapping.
        :returns: ``True`` when the binding is unscoped or the event's
            target tool matches one of :attr:`applies_to_tools`.
        """
        if not self.applies_to_tools:
            return True
        target = event.get("target")
        if not isinstance(target, str):
            return False
        return any(
            target == name or target.endswith(f"__{name}") for name in self.applies_to_tools
        )


def _decision_parts(decision: object) -> tuple[str, tuple[str, ...]] | None:
    """
    Read the shared ``(outcome, reason_codes)`` shape off a decision.

    Read structurally rather than by type: every kernel in this package
    returns its own frozen dataclass, and they share the shape, not a
    base class.

    :param decision: The kernel's return value.
    :returns: The outcome and its reason codes, or ``None`` when the
        value is not a decision.
    """
    outcome = getattr(decision, "outcome", None)
    codes = getattr(decision, "reason_codes", None)
    if not isinstance(outcome, str) or not isinstance(codes, (tuple, list)):
        return None
    if not all(isinstance(code, str) for code in codes):
        return None
    return outcome, tuple(codes)


def assess(binding: KernelBinding, event: Mapping[str, object]) -> KernelVerdict:
    """
    Run one attached kernel against one runtime event.

    Total by construction: every failure mode becomes a verdict rather
    than an exception, so one broken binding cannot take down the batch
    it happens to sit in.

    :param binding: The attachment to evaluate.
    :param event: The runtime event mapping.
    :returns: A :class:`KernelVerdict`. Failure modes fail closed at
        :data:`CRITICAL`, except an unprojectable input, which is
        :data:`UNASSESSED` and left for the gate to decide explicitly.
    """
    if not binding.applies(event):
        return KernelVerdict(
            kernel=binding.name,
            status=STATUS_NOT_APPLICABLE,
            severity=CLEAR,
        )

    projection = project_inputs(binding.inputs, event)
    if not projection.ready:
        return KernelVerdict(
            kernel=binding.name,
            status=STATUS_UNPROJECTABLE,
            severity=UNASSESSED,
            reason_codes=(UNPROJECTABLE_INPUT,),
            missing_inputs=projection.missing,
        )

    assert projection.kwargs is not None  # ready implies resolved
    try:
        decision = binding.kernel(**binding.constants, **projection.kwargs)
    except Exception as exc:  # noqa: BLE001 — containment is the point
        return KernelVerdict(
            kernel=binding.name,
            status=STATUS_KERNEL_FAILED,
            severity=CRITICAL,
            reason_codes=(KERNEL_RAISED,),
            detail=type(exc).__name__,
        )

    parts = _decision_parts(decision)
    if parts is None:
        return KernelVerdict(
            kernel=binding.name,
            status=STATUS_KERNEL_FAILED,
            severity=CRITICAL,
            reason_codes=(MALFORMED_DECISION,),
            detail=type(decision).__name__,
        )

    outcome, codes = parts
    severity = binding.severity_by_outcome.get(outcome)
    if severity is None:
        return KernelVerdict(
            kernel=binding.name,
            status=STATUS_ASSESSED,
            severity=CRITICAL,
            outcome=outcome,
            reason_codes=(UNKNOWN_OUTCOME, *codes),
        )
    return KernelVerdict(
        kernel=binding.name,
        status=STATUS_ASSESSED,
        severity=severity,
        outcome=outcome,
        reason_codes=codes,
    )


# ── Folding a batch ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FoldedAssessment:
    """
    One batch of verdicts reduced to what a gate needs.

    :param severity: The most severe comparable verdict, :data:`CLEAR`
        when there is none.
    :param unassessed: Names of kernels that could not be evaluated, in
        verdict order. Kept apart from *severity* so a gate cannot
        mistake "not evaluated" for "evaluated clear".
    :param reason_codes: Every contributing code, qualified as
        ``"<kernel>:<code>"``, in verdict order and deduplicated stably.
    :param verdicts: The verdicts as folded, for diagnosis.
    """

    severity: str
    unassessed: tuple[str, ...]
    reason_codes: tuple[str, ...]
    verdicts: tuple[KernelVerdict, ...]


def fold(verdicts: Iterable[KernelVerdict]) -> FoldedAssessment:
    """
    Reduce a batch of verdicts the way the strictest member decides.

    :param verdicts: Verdicts in binding-declaration order.
    :returns: The :class:`FoldedAssessment` for the batch.
    """
    ordered = tuple(verdicts)
    severity = CLEAR
    unassessed: list[str] = []
    codes: list[str] = []
    seen: set[str] = set()
    for verdict in ordered:
        if verdict.severity == UNASSESSED:
            unassessed.append(verdict.kernel)
        elif is_more_severe(verdict.severity, severity, reflexive=False):
            severity = verdict.severity
        for code in verdict.reason_codes:
            qualified = f"{verdict.kernel}:{code}"
            if qualified not in seen:
                seen.add(qualified)
                codes.append(qualified)
    return FoldedAssessment(
        severity=severity,
        unassessed=tuple(unassessed),
        reason_codes=tuple(codes),
        verdicts=ordered,
    )


# ── The gate: assessment is not the decision ─────────────────────


@dataclass(frozen=True, slots=True)
class GateProfile:
    """
    Turns an assessment into a gate action.

    Kept separate from the kernels on purpose: a kernel says how bad
    something is, and one declared profile says what the platform does
    about it. Tuning strictness is then a config change in one place
    rather than an edit spread across every kernel.

    :param ask_at: Severity at or above which the action is
        :data:`ACTION_ASK`. ``None`` disables asking.
    :param deny_at: Severity at or above which the action is
        :data:`ACTION_DENY`. ``None`` disables denying.
    :param unassessed_action: What to do when a kernel could not be
        evaluated. Defaults to :data:`ACTION_ALLOW` so attaching a
        kernel never changes behaviour on its own; raise it once the
        wiring slice can supply the inputs.
    :param report_only: Dry-run. The assessment is produced in full but
        the action is always :data:`ACTION_ALLOW`, so a tightening can
        be observed before it bites.
    :raises ValueError: On a non-comparable threshold, an unknown
        action, or a deny threshold below the ask threshold.
    """

    ask_at: str | None = ELEVATED
    deny_at: str | None = CRITICAL
    unassessed_action: GateAction = ACTION_ALLOW
    report_only: bool = False

    def __post_init__(self) -> None:
        for label, threshold in (("ask_at", self.ask_at), ("deny_at", self.deny_at)):
            if threshold is None:
                continue
            if threshold not in _LADDER:
                raise ValueError(
                    f"GateProfile {label}={threshold!r} is not a comparable "
                    f"severity; expected one of {sorted(_LADDER)} or None",
                )
        if self.unassessed_action not in _ACTION_STRICTNESS:
            raise ValueError(
                f"GateProfile unassessed_action={self.unassessed_action!r} is not "
                f"a gate action; expected one of {sorted(_ACTION_STRICTNESS)}",
            )
        if (
            self.ask_at is not None
            and self.deny_at is not None
            and is_more_severe(self.ask_at, self.deny_at, reflexive=False)
        ):
            raise ValueError(
                f"GateProfile deny_at={self.deny_at!r} is below "
                f"ask_at={self.ask_at!r}; a denial threshold cannot sit under "
                f"the threshold that only asks",
            )

    def action_for(self, assessment: FoldedAssessment) -> GateAction:
        """
        Decide the gate action for one folded assessment.

        :param assessment: The batch's :class:`FoldedAssessment`.
        :returns: :data:`ACTION_ALLOW`, :data:`ACTION_ASK` or
            :data:`ACTION_DENY`.
        """
        if self.report_only:
            return ACTION_ALLOW
        action: GateAction = ACTION_ALLOW
        if self.deny_at is not None and is_more_severe(assessment.severity, self.deny_at):
            action = ACTION_DENY
        elif self.ask_at is not None and is_more_severe(assessment.severity, self.ask_at):
            action = ACTION_ASK
        if assessment.unassessed and (
            _ACTION_STRICTNESS[self.unassessed_action] > _ACTION_STRICTNESS[action]
        ):
            action = self.unassessed_action
        return action


def evaluate_bindings(
    bindings: Sequence[KernelBinding],
    event: Mapping[str, object],
) -> FoldedAssessment:
    """
    Assess every binding against one event and fold the result.

    :param bindings: Attachments in declaration order.
    :param event: The runtime event mapping.
    :returns: The folded assessment for the batch.
    """
    return fold(assess(binding, event) for binding in bindings)
