"""
Did the change help? — candidate evaluation over the ledger.

The self-improvement gate
(:mod:`omnigent.orchestration.self_improvement_audit`) refuses a
candidate that carries no passing evaluation, and can demand a held-out
split. Nothing in this platform could produce one: there are no
evaluation packs, and the obvious way to build them — replay real tasks
through real vendors before and after a change — is the wrong move on
this host. The ledger's own top finding is a provider quota wall at
``x20 / established``; an evaluation harness whose cost is provider
calls would spend the scarcest resource the platform has to measure
itself, and would be flaky on top.

So the evaluation is deterministic and free: it asks the corpus.

A candidate claims to fix something. Split the observation log at the
moment the change landed — everything before is the **baseline**,
everything after is the **held-out** window. That window is held out in
the strict sense: at the moment the change was written it did not exist
yet, so nothing could have been tuned to it. Then compare failure
classes across the split:

- **resolved** — recurred before, absent after;
- **persisting** — recurs on both sides;
- **regressed** — absent before, appears after.

Three rules keep the comparison honest.

*Rates, not counts.* The two windows are almost never the same length.
A class seen 8 times in six days and 2 times in one day did not
improve — it got slightly worse. Everything is compared as occurrences
per day, and the raw counts travel alongside so a reader can check.

*Fail closed on thin evidence.* A held-out window of ten minutes proves
nothing, and an empty one proves nothing twice. Below an explicit
duration floor the verdict is :data:`INSUFFICIENT`, never
:data:`PASS` — the whole point of the gate is that "no evidence" and
"evidence of no problem" are different answers.

*Only an answered question can pass.* A candidate that names no target
gets :data:`INSUFFICIENT`, not :data:`PASS`: "nothing new broke" is not
"the change helped", and without this a corpus recurring at an
unchanged rate would emit passing held-out evidence. A target too rare
to have been established in the baseline, or whose rate merely drifted
down instead of collapsing, is held to the same line.

Everything here is pure: the split moment, the floors, and "now" are
arguments. The output converts to exactly the ``EvidenceRef`` shape
``python -m omnigent.orchestration.checker --kind self_improvement``
accepts, which is what makes the benchmark's three pieces — corpus,
evaluation, gate — one chain instead of three parts that never touch.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from omnigent.failure_ledger.mining import (
    CONFIDENCE_ESTABLISHED,
    ESTABLISHED_AT,
    LedgerEntry,
    Observation,
    fold,
)

# ── Verdicts ─────────────────────────────────────────────────────

#: The targeted class stopped recurring and nothing established
#: appeared in its place.
PASS = "PASS"
#: The targeted class still recurs, or a new established class showed
#: up after the change.
FAIL = "FAIL"
#: The windows cannot support either answer. Never treated as a pass.
INSUFFICIENT = "INSUFFICIENT"

# ── Reason codes, in canonical priority order ────────────────────

MALFORMED_REQUEST = "MALFORMED_REQUEST"
HELD_OUT_WINDOW_TOO_SHORT = "HELD_OUT_WINDOW_TOO_SHORT"
HELD_OUT_WINDOW_EMPTY = "HELD_OUT_WINDOW_EMPTY"
BASELINE_WINDOW_TOO_SHORT = "BASELINE_WINDOW_TOO_SHORT"
BASELINE_WINDOW_EMPTY = "BASELINE_WINDOW_EMPTY"
TARGET_NOT_DECLARED = "TARGET_NOT_DECLARED"
TARGET_NOT_IN_BASELINE = "TARGET_NOT_IN_BASELINE"
TARGET_BASELINE_TOO_SPARSE = "TARGET_BASELINE_TOO_SPARSE"
TARGET_STILL_RECURRING = "TARGET_STILL_RECURRING"
NEW_ESTABLISHED_FAILURE = "NEW_ESTABLISHED_FAILURE"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_REQUEST,
    HELD_OUT_WINDOW_TOO_SHORT,
    HELD_OUT_WINDOW_EMPTY,
    BASELINE_WINDOW_TOO_SHORT,
    BASELINE_WINDOW_EMPTY,
    TARGET_NOT_DECLARED,
    TARGET_NOT_IN_BASELINE,
    TARGET_BASELINE_TOO_SPARSE,
    TARGET_STILL_RECURRING,
    NEW_ESTABLISHED_FAILURE,
)

#: Default floor for the held-out window. One day is the shortest span
#: over which this platform's daily rhythm (scheduled runs, quota
#: windows that reset on a clock) can plausibly show up at all.
DEFAULT_MIN_HELD_OUT_SECONDS = 86400

#: How much of the target's recurrence rate may survive and still count
#: as fixed. "Strictly less than before" is not an effect: at these
#: counts six occurrences becoming five is noise, and a gate that reads
#: it as a fix will certify drift. Halving is the weakest claim worth
#: calling a fix.
MAX_SURVIVING_RATE_FRACTION = 0.5

#: Baseline occurrences the target needs before a fix can be claimed at
#: all — the same bar the ledger uses to call a class established. Below
#: it the class was never shown to recur, so its absence afterwards
#: shows nothing either.
MIN_TARGET_BASELINE_OBSERVATIONS = ESTABLISHED_AT

_SECONDS_PER_DAY = 86400

#: Evidence kind recorded on the emitted reference, so a reader of a
#: self-improvement receipt can tell where the evidence came from.
EVIDENCE_KIND = "failure_mining"

#: Split label the gate recognizes for evidence a candidate could not
#: have been tuned on.
SPLIT_HELD_OUT = "held-out"


# ── Records ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ClassRate:
    """One failure class's recurrence on both sides of the split.

    :param fingerprint: The failure class.
    :param normalized_message: Its identity text, for reading.
    :param surface: Attributed surface.
    :param baseline_count: Occurrences before the change.
    :param held_out_count: Occurrences after it.
    :param baseline_per_day: ``baseline_count`` over the baseline
        window's length in days. ``None`` when that window has no
        measurable duration.
    :param held_out_per_day: Same for the held-out window.
    """

    fingerprint: str
    normalized_message: str
    surface: str
    baseline_count: int
    held_out_count: int
    baseline_per_day: float | None
    held_out_per_day: float | None


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """The outcome of one :func:`evaluate_candidate` call.

    :param verdict: :data:`PASS`, :data:`FAIL` or :data:`INSUFFICIENT`.
    :param reason_codes: Violations in canonical priority order; empty
        exactly when ``verdict`` is :data:`PASS`.
    :param baseline_seconds: Duration of the baseline window.
    :param held_out_seconds: Duration of the held-out window.
    :param baseline_observations: Observations before the change.
    :param held_out_observations: Observations after it.
    :param resolved: Classes that recurred before and are absent after.
    :param persisting: Classes present on both sides.
    :param regressed: Classes absent before and present after.
    :param target: The targeted class's rates, or ``None`` when no
        target was named or it never appeared in the baseline.
    """

    verdict: str
    reason_codes: tuple[str, ...]
    baseline_seconds: int
    held_out_seconds: int
    baseline_observations: int
    held_out_observations: int
    resolved: tuple[ClassRate, ...] = ()
    persisting: tuple[ClassRate, ...] = ()
    regressed: tuple[ClassRate, ...] = ()
    target: ClassRate | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "resolved", tuple(self.resolved))
        object.__setattr__(self, "persisting", tuple(self.persisting))
        object.__setattr__(self, "regressed", tuple(self.regressed))

    @property
    def passed(self) -> bool:
        """Whether this evaluation may be cited as passing evidence.

        :data:`INSUFFICIENT` is not a pass. Callers must not fold the
        three-way verdict into a boolean anywhere except here, where
        the mapping is stated once.
        """
        return self.verdict == PASS


# ── Helpers ──────────────────────────────────────────────────────


def _require_int(*values: object) -> None:
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("expected an int")


def _window_bounds(observations: Sequence[Observation]) -> tuple[int, int] | None:
    if not observations:
        return None
    stamps = [item.occurred_at for item in observations]
    return min(stamps), max(stamps)


def _per_day(count: int, seconds: int) -> float | None:
    """Occurrences per day, or ``None`` when the window has no span."""
    if seconds <= 0:
        return None
    return round(count * _SECONDS_PER_DAY / seconds, 3)


def _rate(
    *,
    baseline_entry: LedgerEntry | None,
    held_out_entry: LedgerEntry | None,
    baseline_seconds: int,
    held_out_seconds: int,
) -> ClassRate:
    """Build one class's cross-window rates.

    At least one side must be present; the identity text is taken from
    the baseline side when it exists, so a persisting class reads the
    same before and after.
    """
    present = baseline_entry if baseline_entry is not None else held_out_entry
    if present is None:
        raise ValueError("class absent on both sides")
    baseline_count = 0 if baseline_entry is None else baseline_entry.count
    held_out_count = 0 if held_out_entry is None else held_out_entry.count
    return ClassRate(
        fingerprint=present.fingerprint,
        normalized_message=present.normalized_message,
        surface=present.surface,
        baseline_count=baseline_count,
        held_out_count=held_out_count,
        baseline_per_day=_per_day(baseline_count, baseline_seconds),
        held_out_per_day=_per_day(held_out_count, held_out_seconds),
    )


def split_at(
    observations: Sequence[Observation],
    *,
    changed_at: int,
) -> tuple[tuple[Observation, ...], tuple[Observation, ...]]:
    """Split observations into baseline and held-out around a moment.

    An observation exactly at ``changed_at`` belongs to the held-out
    side: the change was already in force when it happened.

    :param observations: The corpus to split.
    :param changed_at: Unix seconds the change landed.
    :returns: ``(baseline, held_out)``.
    """
    _require_int(changed_at)
    baseline = tuple(item for item in observations if item.occurred_at < changed_at)
    held_out = tuple(item for item in observations if item.occurred_at >= changed_at)
    return baseline, held_out


# ── Evaluation ───────────────────────────────────────────────────


def _evaluate(
    observations: Sequence[Observation],
    *,
    changed_at: int,
    now: int,
    target_failure_fingerprint: str | None,
    min_held_out_seconds: int,
) -> EvaluationResult:
    _require_int(changed_at, now, min_held_out_seconds)
    if min_held_out_seconds < 0:
        raise ValueError("min_held_out_seconds is negative")
    if target_failure_fingerprint is not None and not isinstance(target_failure_fingerprint, str):
        raise TypeError("target_failure_fingerprint is not a str")
    if now < changed_at:
        raise ValueError("now precedes the change")

    baseline, held_out = split_at(observations, changed_at=changed_at)
    baseline_bounds = _window_bounds(baseline)
    # Both windows are measured against the change, not against their
    # own observations. For the baseline that closes a fail-open hole:
    # measured as the span between its first and last event, two events
    # a second apart would give a rate of 172800/day and make almost
    # any candidate look like an improvement. Measured to the change, it
    # is the period during which the baseline was actually in force.
    baseline_seconds = 0 if baseline_bounds is None else changed_at - baseline_bounds[0]
    # The held-out window runs to *now*, not to its last observation:
    # a quiet window is the interesting case, and measuring it by its
    # own last event would shrink it to zero exactly when a class
    # stopped recurring.
    held_out_seconds = now - changed_at

    baseline_entries = {entry.fingerprint: entry for entry in fold(baseline)}
    held_out_entries = {entry.fingerprint: entry for entry in fold(held_out)}

    codes: set[str] = set()
    if held_out_seconds < min_held_out_seconds:
        codes.add(HELD_OUT_WINDOW_TOO_SHORT)
    if not held_out and held_out_seconds < min_held_out_seconds:
        # Emptiness only adds information once the window is also short;
        # a long quiet window is the evidence, not a gap in it.
        codes.add(HELD_OUT_WINDOW_EMPTY)
    if not baseline:
        codes.add(BASELINE_WINDOW_EMPTY)
    elif baseline_seconds < min_held_out_seconds:
        # Same floor on both sides: a rate computed over an hour of
        # baseline is not something to compare a week against.
        codes.add(BASELINE_WINDOW_TOO_SHORT)

    resolved: list[ClassRate] = []
    persisting: list[ClassRate] = []
    regressed: list[ClassRate] = []
    for fingerprint, entry in baseline_entries.items():
        counterpart = held_out_entries.get(fingerprint)
        rate = _rate(
            baseline_entry=entry,
            held_out_entry=counterpart,
            baseline_seconds=baseline_seconds,
            held_out_seconds=held_out_seconds,
        )
        (persisting if counterpart is not None else resolved).append(rate)
    for fingerprint, entry in held_out_entries.items():
        if fingerprint in baseline_entries:
            continue
        regressed.append(
            _rate(
                baseline_entry=None,
                held_out_entry=entry,
                baseline_seconds=baseline_seconds,
                held_out_seconds=held_out_seconds,
            )
        )

    target: ClassRate | None = None
    if not target_failure_fingerprint:
        # A candidate that names nothing it fixed cannot be shown to have
        # fixed anything. Without this the whole evaluation degenerates
        # into "nothing new broke", and a corpus recurring at an
        # unchanged rate would emit passing held-out evidence.
        codes.add(TARGET_NOT_DECLARED)
    else:
        baseline_target = baseline_entries.get(target_failure_fingerprint)
        held_out_target = held_out_entries.get(target_failure_fingerprint)
        if baseline_target is None:
            codes.add(TARGET_NOT_IN_BASELINE)
            if held_out_target is not None:
                target = _rate(
                    baseline_entry=None,
                    held_out_entry=held_out_target,
                    baseline_seconds=baseline_seconds,
                    held_out_seconds=held_out_seconds,
                )
        else:
            target = _rate(
                baseline_entry=baseline_target,
                held_out_entry=held_out_target,
                baseline_seconds=baseline_seconds,
                held_out_seconds=held_out_seconds,
            )
            if baseline_target.count < MIN_TARGET_BASELINE_OBSERVATIONS:
                codes.add(TARGET_BASELINE_TOO_SPARSE)
            elif held_out_target is not None and _still_recurring(target):
                codes.add(TARGET_STILL_RECURRING)

    if any(
        entry.confidence == CONFIDENCE_ESTABLISHED
        for fingerprint, entry in held_out_entries.items()
        if fingerprint not in baseline_entries
    ):
        codes.add(NEW_ESTABLISHED_FAILURE)

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in codes)
    verdict = _verdict_for(ordered)
    return EvaluationResult(
        verdict=verdict,
        reason_codes=ordered,
        baseline_seconds=baseline_seconds,
        held_out_seconds=held_out_seconds,
        baseline_observations=len(baseline),
        held_out_observations=len(held_out),
        resolved=tuple(
            sorted(resolved, key=lambda item: (-item.baseline_count, item.fingerprint))
        ),
        persisting=tuple(
            sorted(persisting, key=lambda item: (-item.held_out_count, item.fingerprint))
        ),
        regressed=tuple(
            sorted(regressed, key=lambda item: (-item.held_out_count, item.fingerprint))
        ),
        target=target,
    )


def _still_recurring(target: ClassRate) -> bool:
    """Whether the target's recurrence failed to fall far enough.

    Compared as a rate: two windows of different length make raw counts
    meaningless. The bar is an effect, not a direction — a rate that
    merely drifted down by one occurrence has not been shown to be
    fixed, so anything above
    :data:`MAX_SURVIVING_RATE_FRACTION` of the baseline rate still
    counts as recurring. When either window has no measurable span, any
    remaining occurrence counts as still recurring — the conservative
    reading.
    """
    if target.baseline_per_day is None or target.held_out_per_day is None:
        return target.held_out_count > 0
    return target.held_out_per_day > target.baseline_per_day * MAX_SURVIVING_RATE_FRACTION


def _verdict_for(reason_codes: Sequence[str]) -> str:
    if not reason_codes:
        return PASS
    thin = {
        HELD_OUT_WINDOW_TOO_SHORT,
        HELD_OUT_WINDOW_EMPTY,
        BASELINE_WINDOW_TOO_SHORT,
        BASELINE_WINDOW_EMPTY,
        TARGET_NOT_DECLARED,
        TARGET_NOT_IN_BASELINE,
        TARGET_BASELINE_TOO_SPARSE,
    }
    # Thin evidence is not a failed change: it is an unanswered
    # question, and reporting it as FAIL would punish a candidate for
    # the corpus being young.
    if set(reason_codes) <= thin:
        return INSUFFICIENT
    return FAIL


def evaluate_candidate(
    observations: Sequence[Observation],
    *,
    changed_at: int,
    now: int,
    target_failure_fingerprint: str | None = None,
    min_held_out_seconds: int = DEFAULT_MIN_HELD_OUT_SECONDS,
) -> EvaluationResult:
    """Evaluate a landed change against the failure corpus.

    Pure and total: never raises for any input. A malformed request
    fails closed to :data:`INSUFFICIENT` carrying only
    :data:`MALFORMED_REQUEST` — an unreadable request is never a pass,
    and is not evidence of a broken change either.

    :param observations: The whole corpus; the split is derived here.
    :param changed_at: Unix seconds the change landed.
    :param now: Reference time, supplied by the caller so the same
        inputs always produce the same verdict.
    :param target_failure_fingerprint: The failure class the change
        claimed to fix. Optional: without it the evaluation still
        reports regressions, which is the other half of the question.
    :param min_held_out_seconds: Duration floor for the held-out
        window.
    :returns: An :class:`EvaluationResult`.
    """
    try:
        return _evaluate(
            observations,
            changed_at=changed_at,
            now=now,
            target_failure_fingerprint=target_failure_fingerprint,
            min_held_out_seconds=min_held_out_seconds,
        )
    except (AttributeError, TypeError, ValueError):
        return EvaluationResult(
            verdict=INSUFFICIENT,
            reason_codes=(MALFORMED_REQUEST,),
            baseline_seconds=0,
            held_out_seconds=0,
            baseline_observations=0,
            held_out_observations=0,
        )


def to_evidence_ref(
    result: EvaluationResult,
    *,
    candidate_fingerprint: str,
) -> dict[str, object]:
    """Render an evaluation as the gate's ``EvidenceRef`` payload.

    The shape is exactly what
    ``python -m omnigent.orchestration.checker --kind self_improvement``
    accepts in its ``evidence`` list. ``bound_fingerprint`` is the
    *candidate's* fingerprint — the change set the gate is judging —
    not a failure class: evidence has to be bound to the thing it
    supports, or the gate's ``EVIDENCE_NOT_BOUND_TO_CANDIDATE`` check
    is meaningless.

    :param result: The evaluation to cite.
    :param candidate_fingerprint: Fingerprint reported by the
        self-improvement audit for this candidate.
    :returns: A JSON-ready dict.
    :raises TypeError: When ``candidate_fingerprint`` is not a string.
    """
    if not isinstance(candidate_fingerprint, str):
        raise TypeError("candidate_fingerprint is not a str")
    return {
        "kind": EVIDENCE_KIND,
        "split": SPLIT_HELD_OUT,
        "bound_fingerprint": candidate_fingerprint,
        "passed": result.passed,
    }
