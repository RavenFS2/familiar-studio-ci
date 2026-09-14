"""
Turn-progress kernel: is the agent working, or only talking about it?

The platform already catches an agent that repeats itself with its hands:
``safety.detect_loop`` counts identical tool calls in a window and
escalates a run of identical failures into a dead-route diagnostic. What
nothing watches is the opposite failure — an agent that stops calling
tools and keeps emitting messages. No policy in the platform looks at the
``response`` phase at all, so "talked, never acted" is only ever noticed
afterwards, by reading transcripts.

This kernel answers that question from a bounded trail of marks: what
kind of thing happened, in order, since the user last spoke. It holds no
state and reads no I/O; a policy records the marks, and the shared
attachment layer (:mod:`omnigent.orchestration.kernel_attachment`) turns
the outcome into a verdict.

Concept adapted from the OpenHands Software Agent SDK (MIT), whose
``StuckDetector`` scores four patterns over the events since the last
user message. Three of its four already have an equivalent here, so only
the monologue is implemented; the window rule — a user message resets the
count — is taken from it, and the implementation is independent.

Reason codes, in canonical priority order:

1. ``INVALID_THRESHOLD`` — reported alone.
2. ``MALFORMED_TRAIL`` — reported alone.
3. ``MONOLOGUE_STREAK``
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# ── Marks ────────────────────────────────────────────────────────

#: The user spoke. Resets the window: what came before is a past turn.
MARK_REQUEST = "request"
#: The agent called a tool — it acted.
MARK_ACTION = "action"
#: The agent emitted a message without acting.
MARK_RESPONSE = "response"

_MARKS = frozenset({MARK_REQUEST, MARK_ACTION, MARK_RESPONSE})

# ── Outcomes ─────────────────────────────────────────────────────

PROGRESSING = "PROGRESSING"
MONOLOGUE = "MONOLOGUE"
MALFORMED_INPUT = "MALFORMED_INPUT"

# ── Reason codes ─────────────────────────────────────────────────

INVALID_THRESHOLD = "INVALID_THRESHOLD"
MALFORMED_TRAIL = "MALFORMED_TRAIL"
MONOLOGUE_STREAK = "MONOLOGUE_STREAK"

# ── Defaults ─────────────────────────────────────────────────────

#: Consecutive messages without an action before the run counts as a
#: monologue. Three is the donor's default and matches the platform's own
#: ``detect_loop`` repeat threshold.
DEFAULT_MONOLOGUE_THRESHOLD = 3

#: Marks kept in the trail. Comfortably longer than any threshold, short
#: enough that the trail stays a cheap value in session state.
DEFAULT_TRAIL_LIMIT = 40


@dataclass(frozen=True, slots=True)
class ProgressDecision:
    """
    The outcome of one :func:`evaluate_turn_progress` call.

    :param outcome: :data:`PROGRESSING`, :data:`MONOLOGUE` or
        :data:`MALFORMED_INPUT`.
    :param reason_codes: Findings in canonical priority order; empty
        exactly when *outcome* is :data:`PROGRESSING`.
    :param monologue_streak: Trailing run of messages with no action, e.g.
        ``3``. Zero when the agent's last mark was an action, and zero on
        malformed input — a number that was never measured is not
        reported as if it were.
    :param marks_since_request: Size of the window the decision read.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    monologue_streak: int
    marks_since_request: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


def _as_marks(trail: object) -> list[object] | None:
    """
    Read a trail value as a list of entries.

    :param trail: The stored value, which may be anything at all.
    :returns: The entries, or ``None`` when the value is not a trail. A
        bare ``str`` is rejected on purpose: it is a sequence of
        characters and would otherwise read as a run of unknown marks.
    """
    if isinstance(trail, str) or not isinstance(trail, Sequence):
        return None
    return list(trail)


def record_mark(
    trail: object,
    mark: str,
    limit: int = DEFAULT_TRAIL_LIMIT,
) -> tuple[str, ...]:
    """
    Append a mark to a trail, keeping it bounded.

    Never raises on the *trail*: session state can hold anything, and a
    recorder that dies on corrupt state would take the turn down with it.
    An unusable value is replaced by a fresh trail; corrupt entries in a
    real list are preserved, so :func:`evaluate_turn_progress` reports
    them rather than the recorder hiding them.

    :param trail: The current trail value from session state.
    :param mark: One of :data:`MARK_REQUEST`, :data:`MARK_ACTION`,
        :data:`MARK_RESPONSE`.
    :param limit: Maximum marks to keep; the oldest are dropped.
    :returns: The new trail.
    :raises ValueError: If *mark* is not a known mark or *limit* is below
        one — both are caller mistakes, not data.
    """
    if mark not in _MARKS:
        raise ValueError(f"{mark!r} is not a turn mark; expected one of {sorted(_MARKS)}")
    if limit < 1:
        raise ValueError(f"trail limit must be at least 1, got {limit}")
    entries = _as_marks(trail) or []
    entries.append(mark)
    return tuple(entries[-limit:])  # type: ignore[arg-type]


def evaluate_turn_progress(
    trail: object,
    monologue_threshold: int = DEFAULT_MONOLOGUE_THRESHOLD,
) -> ProgressDecision:
    """
    Decide whether the agent has been talking instead of working.

    Pure and total: never raises. Only the marks after the last
    :data:`MARK_REQUEST` are read, so a monologue is always about the
    current turn, and only the *trailing* run counts — three messages
    followed by a tool call is an agent that got going.

    :param trail: The recorded marks, oldest first.
    :param monologue_threshold: Messages without an action that make a
        monologue. Must be at least one.
    :returns: A :class:`ProgressDecision`.
    """
    if not isinstance(monologue_threshold, int) or monologue_threshold < 1:
        return ProgressDecision(MALFORMED_INPUT, (INVALID_THRESHOLD,), 0, 0)

    entries = _as_marks(trail)
    if entries is None or any(entry not in _MARKS for entry in entries):
        return ProgressDecision(MALFORMED_INPUT, (MALFORMED_TRAIL,), 0, 0)

    window = entries
    for index in range(len(entries) - 1, -1, -1):
        if entries[index] == MARK_REQUEST:
            window = entries[index + 1 :]
            break

    streak = 0
    for entry in reversed(window):
        if entry != MARK_RESPONSE:
            break
        streak += 1

    if streak >= monologue_threshold:
        return ProgressDecision(MONOLOGUE, (MONOLOGUE_STREAK,), streak, len(window))
    return ProgressDecision(PROGRESSING, (), streak, len(window))
