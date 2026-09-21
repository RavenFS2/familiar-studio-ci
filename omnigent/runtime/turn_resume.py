"""Deterministic turn-resume planner — the pure reducer for interrupted turns.

The pattern is Jixu's (joe960913/Jixu, MIT): execution is an immutable event
log, and recovery replays recorded events through a PURE reducer that never
re-calls a live model or tool. This module is that reducer for FS. It does not
resume anything by itself — it decides, deterministically, what a resumer WOULD
do for each recorded tool call of an interrupted turn, using the replay-safety
taxonomy (:mod:`omnigent.runtime.replay_safety`) for the calls whose outcome
was never recorded.

The rule, per recorded call:

- A COMPLETED call (a ``function_call`` paired with its ``function_call_output``
  by ``call_id``) → :data:`ResumeAction.REPLAY_RECORDED`. The outcome is known,
  so it is re-derived from the record, never re-executed — regardless of the
  tool's tier. This is the load-bearing safety property: a known outcome is
  never re-run.
- An INTERRUPTED call (a ``function_call`` with no matching output) → depends on
  the tool's replay-safety: SAFE → :data:`ResumeAction.RE_EXECUTE` (harmless to
  re-run); UNSAFE or NEEDS_RESOLUTION → :data:`ResumeAction.NEEDS_RESOLUTION`,
  because we cannot tell whether the effect happened. The plan HALTS at the
  first such call — a resumer must not proceed past an unresolved effect.

A turn is :attr:`ResumePlan.resumable` only when no interrupted call needs
resolution. Pure, deterministic, and side-effect-free: it makes no live model
or tool calls and changes no runtime behaviour. Driving a live interrupted turn
from a plan is a separate slice.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from omnigent.runtime.replay_safety import ReplaySafety, classify, is_replay_safe


class ResumeAction(str, Enum):
    """What a resumer should do with one recorded call."""

    REPLAY_RECORDED = "replay_recorded"
    RE_EXECUTE = "re_execute"
    NEEDS_RESOLUTION = "needs_resolution"


@dataclass(frozen=True)
class RecordedCall:
    """One tool call as recorded in a turn's event log.

    :param call_id: The tool-use id linking a ``function_call`` to its output.
    :param tool: The dispatched tool name.
    :param completed: Whether a ``function_call_output`` was recorded for it.
    """

    call_id: str
    tool: str
    completed: bool


@dataclass(frozen=True)
class ResumeStep:
    """The resume decision for one recorded call."""

    call_id: str
    tool: str
    action: ResumeAction
    reason: str


@dataclass(frozen=True)
class ResumePlan:
    """The full resume decision for an interrupted turn.

    :param steps: One :class:`ResumeStep` per recorded call, in order, up to and
        including the first call that halts the plan.
    :param resumable: ``True`` iff the turn can be resumed with no operator
        intervention (no interrupted call needs resolution).
    :param halt_at: The ``call_id`` of the first call needing resolution, or
        ``None`` when the whole turn is resumable.
    """

    steps: tuple[ResumeStep, ...]
    resumable: bool
    halt_at: str | None


def plan_resume(calls: list[RecordedCall]) -> ResumePlan:
    """Produce a deterministic resume plan for an interrupted turn.

    :param calls: The recorded tool calls, in execution order.
    :returns: The :class:`ResumePlan`.
    """
    steps: list[ResumeStep] = []
    halt_at: str | None = None
    for call in calls:
        if call.completed:
            steps.append(
                ResumeStep(
                    call_id=call.call_id,
                    tool=call.tool,
                    action=ResumeAction.REPLAY_RECORDED,
                    reason="outcome recorded; re-derive from the event log, never re-run",
                )
            )
            continue
        # Interrupted: no recorded outcome.
        if is_replay_safe(call.tool):
            steps.append(
                ResumeStep(
                    call_id=call.call_id,
                    tool=call.tool,
                    action=ResumeAction.RE_EXECUTE,
                    reason="interrupted read/idempotent call; safe to re-run",
                )
            )
            continue
        # UNSAFE / NEEDS_RESOLUTION interrupted call: the effect is unknown.
        tier = classify(call.tool).safety
        reason = (
            "interrupted mutating call; effect unknown without a recorded outcome"
            if tier is ReplaySafety.UNSAFE
            else "interrupted call with unknowable outcome; operator must resolve"
        )
        steps.append(
            ResumeStep(
                call_id=call.call_id,
                tool=call.tool,
                action=ResumeAction.NEEDS_RESOLUTION,
                reason=reason,
            )
        )
        halt_at = call.call_id
        break  # a resumer must not proceed past an unresolved effect
    return ResumePlan(steps=tuple(steps), resumable=halt_at is None, halt_at=halt_at)


def recorded_calls_from_items(items: list[dict[str, Any]]) -> list[RecordedCall]:
    """Parse FS session items into the ordered recorded calls of a turn.

    FS records a tool call as a ``function_call`` item (carrying ``call_id`` and
    ``name``) and its result as a ``function_call_output`` item (carrying the
    same ``call_id``). A call with a matching output is completed; one without
    is interrupted. A reused ``call_id`` is ambiguous even if an output exists:
    only a one-call/one-output pairing is considered complete, and the most
    conservative tool name sharing that id is retained. Items of other types are
    ignored.

    :param items: The session items, in order (as returned by the items API).
    :returns: The recorded calls, in first-seen order.
    """
    output_counts: dict[str, int] = {}
    call_names: dict[str, list[str]] = {}
    ordered_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str):
            continue
        if item.get("type") == "function_call_output":
            output_counts[call_id] = output_counts.get(call_id, 0) + 1
            continue
        if item.get("type") != "function_call":
            continue
        if call_id not in call_names:
            ordered_ids.append(call_id)
            call_names[call_id] = []
        call_names[call_id].append(str(item.get("name", "")))

    calls: list[RecordedCall] = []
    for call_id in ordered_ids:
        names = call_names[call_id]
        # If a producer reused an id, retain a non-replay-safe interpretation
        # whenever one exists. Otherwise a safe duplicate could hide a shell
        # or write call that happened to use the same id later in the log.
        tool = next((name for name in names if not is_replay_safe(name)), names[0])
        calls.append(
            RecordedCall(
                call_id=call_id,
                tool=tool,
                completed=len(names) == 1 and output_counts.get(call_id, 0) == 1,
            )
        )
    return calls


def plan_resume_from_items(items: list[dict[str, Any]]) -> ResumePlan:
    """Convenience: parse session items and plan the resume in one call."""
    return plan_resume(recorded_calls_from_items(items))
