"""Temporal-as-idea: deterministic durable-run reducer.

Not a Temporal cluster. Useful Temporal primitives live here as a pure
event fold: activities, retries, heartbeats, timers, signals with payload,
child runs, continue-as-new, saga compensations, version, queue/priority.
The clock is always caller-supplied ``now`` (unix seconds) so replay stays
deterministic. Persistence and LLM calls stay outside this module.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

ActivityKind = Literal["llm", "git", "review", "shell", "other"]
Phase = Literal[
    "empty",
    "ready",
    "awaiting_activity",
    "awaiting_retry",
    "awaiting_timer",
    "awaiting_signal",
    "awaiting_child",
    "awaiting_compensate",
    "completed",
    "failed",
]
CommandKind = Literal[
    "start",
    "schedule_activity",
    "heartbeat",
    "complete_activity",
    "fail_activity",
    "cancel",
    "retry_activity",
    "set_timer",
    "fire_timer",
    "await_signal",
    "signal",
    "spawn_child",
    "child_completed",
    "child_failed",
    "compensate",
    "continue_as_new",
    "complete",
    "fail",
]

_TERMINAL: frozenset[str] = frozenset({"completed", "failed"})
_ACTIVITY_KINDS: frozenset[str] = frozenset({"llm", "git", "review", "shell", "other"})
_MAX_ID = 64
_MAX_GOAL = 4000
_MAX_NOTE = 2000
_MAX_ATTEMPTS = 20
_MAX_BACKOFF = 86400 * 7
_MAX_PRIORITY = 9

__all__ = [
    "ActivityKind",
    "CommandKind",
    "DurableCommand",
    "DurableDecision",
    "DurableEvent",
    "DurableSnapshot",
    "Phase",
    "apply_command",
    "empty_snapshot",
    "reconcile",
    "replay",
]


@dataclass(frozen=True)
class DurableEvent:
    """One append-only history record."""

    seq: int
    kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DurableSnapshot:
    """Replay result. Never store LLM output here as something to re-call."""

    run_id: str = ""
    goal: str = ""
    phase: Phase = "empty"
    history: tuple[DurableEvent, ...] = ()
    version: int = 1
    queue: str = "default"
    priority: int = 0
    open_activity_id: str | None = None
    open_activity_kind: str | None = None
    activity_attempt: int = 0
    activity_max_attempts: int = 1
    activity_backoff_seconds: int = 0
    activity_heartbeat_timeout: int | None = None
    activity_scheduled_at: int | None = None
    last_heartbeat_at: int | None = None
    next_retry_at: int | None = None
    open_timer_id: str | None = None
    wake_at: int | None = None
    waiting_signal: str | None = None
    last_signal_payload: Mapping[str, Any] | None = None
    last_error: str | None = None
    task_ids: tuple[str, ...] = ()
    child_session_ids: tuple[str, ...] = ()
    parent_run_id: str | None = None
    child_run_ids: tuple[str, ...] = ()
    open_child_run_id: str | None = None
    continued_from: str | None = None
    continued_as: str | None = None
    compensations: tuple[tuple[str, str], ...] = ()
    open_idempotency_key: str | None = None
    completed_idempotency_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class DurableCommand:
    """A proposed next step. The reducer either records it or refuses."""

    kind: CommandKind
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DurableDecision:
    """Fail-closed result of :func:`apply_command`."""

    accepted: bool
    snapshot: DurableSnapshot
    reason: str | None = None


def empty_snapshot() -> DurableSnapshot:
    """Return the pre-start state."""
    return DurableSnapshot()


def replay(events: tuple[DurableEvent, ...] | list[DurableEvent]) -> DurableSnapshot:
    """Rebuild snapshot by folding history. Order is the only clock."""
    snap = empty_snapshot()
    for event in events:
        snap = _fold(snap, event)
    return snap


def apply_command(snapshot: DurableSnapshot, command: DurableCommand) -> DurableDecision:
    """Accept one command or refuse without mutating history."""
    refusal = _refuse(snapshot, command)
    if refusal is not None:
        return DurableDecision(accepted=False, snapshot=snapshot, reason=refusal)
    event = DurableEvent(
        seq=len(snapshot.history) + 1,
        kind=command.kind,
        payload=dict(command.payload),
    )
    return DurableDecision(accepted=True, snapshot=_fold(snapshot, event), reason=None)


def reconcile(snapshot: DurableSnapshot, now: int) -> DurableCommand | None:
    """Return the next due system command for ``now``, or None.

    Callers apply the command, then call again until None. Never uses wall clock.
    """
    if not isinstance(now, int) or now < 0:
        return None
    if (
        snapshot.phase == "awaiting_timer"
        and snapshot.wake_at is not None
        and now >= snapshot.wake_at
    ):
        return DurableCommand(kind="fire_timer", payload={"timer_id": snapshot.open_timer_id})
    if (
        snapshot.phase == "awaiting_retry"
        and snapshot.next_retry_at is not None
        and now >= snapshot.next_retry_at
        and snapshot.open_activity_id is not None
    ):
        return DurableCommand(
            kind="retry_activity",
            payload={"activity_id": snapshot.open_activity_id, "now": now},
        )
    if snapshot.phase == "awaiting_activity" and snapshot.activity_heartbeat_timeout:
        base = snapshot.last_heartbeat_at or snapshot.activity_scheduled_at
        if base is not None and now - base > snapshot.activity_heartbeat_timeout:
            return DurableCommand(
                kind="fail_activity",
                payload={
                    "activity_id": snapshot.open_activity_id,
                    "error": "heartbeat_timeout",
                    "now": now,
                },
            )
    return None


def _id(value: Any, _field: str) -> str | None:
    if not isinstance(value, str) or not value or len(value) > _MAX_ID:
        return None
    if any(ch.isspace() for ch in value):
        return None
    return value


def _int(value: Any, *, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < minimum or value > maximum:
        return None
    return value


def _payload_map(value: Any) -> Mapping[str, Any] | None:
    if value is None:
        return {}
    if not isinstance(value, dict):
        return None
    if len(value) > 32:
        return None
    return value


def _refuse(snapshot: DurableSnapshot, command: DurableCommand) -> str | None:
    kind = command.kind
    payload = command.payload
    if snapshot.phase in _TERMINAL and kind != "compensate":
        return "run_terminal"
    if kind == "start":
        if snapshot.phase != "empty":
            return "already_started"
        if _id(payload.get("run_id"), "run_id") is None:
            return "invalid_run_id"
        goal = payload.get("goal")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > _MAX_GOAL:
            return "invalid_goal"
        if (
            payload.get("version") is not None
            and _int(payload.get("version"), minimum=1, maximum=9999) is None
        ):
            return "invalid_version"
        if (
            payload.get("priority") is not None
            and _int(payload.get("priority"), minimum=0, maximum=_MAX_PRIORITY) is None
        ):
            return "invalid_priority"
        queue = payload.get("queue", "default")
        if not isinstance(queue, str) or not queue or len(queue) > _MAX_ID:
            return "invalid_queue"
        return None
    if snapshot.phase == "empty":
        return "not_started"
    if kind == "schedule_activity":
        if snapshot.phase != "ready":
            return "not_ready_for_activity"
        if _id(payload.get("activity_id"), "activity_id") is None:
            return "invalid_activity_id"
        if payload.get("kind") not in _ACTIVITY_KINDS:
            return "invalid_activity_kind"
        if (
            payload.get("max_attempts") is not None
            and _int(payload.get("max_attempts"), minimum=1, maximum=_MAX_ATTEMPTS) is None
        ):
            return "invalid_max_attempts"
        if (
            payload.get("backoff_seconds") is not None
            and _int(payload.get("backoff_seconds"), minimum=0, maximum=_MAX_BACKOFF) is None
        ):
            return "invalid_backoff"
        if (
            payload.get("heartbeat_timeout_seconds") is not None
            and _int(payload.get("heartbeat_timeout_seconds"), minimum=1, maximum=_MAX_BACKOFF)
            is None
        ):
            return "invalid_heartbeat_timeout"
        if (
            payload.get("now") is not None
            and _int(payload.get("now"), minimum=0, maximum=2**31) is None
        ):
            return "invalid_now"
        key = payload.get("idempotency_key")
        if key is not None:
            if _id(key, "idempotency_key") is None:
                return "invalid_idempotency_key"
            if key in snapshot.completed_idempotency_keys:
                return "duplicate_idempotency"
        return None
    if kind == "heartbeat":
        if snapshot.phase != "awaiting_activity":
            return "no_open_activity"
        if payload.get("activity_id") != snapshot.open_activity_id:
            return "activity_mismatch"
        if _int(payload.get("at"), minimum=0, maximum=2**31) is None:
            return "invalid_at"
        return None
    if kind == "complete_activity":
        if snapshot.phase != "awaiting_activity":
            return "no_open_activity"
        if payload.get("activity_id") != snapshot.open_activity_id:
            return "activity_mismatch"
        return None
    if kind == "fail_activity":
        if snapshot.phase != "awaiting_activity":
            return "no_open_activity"
        if payload.get("activity_id") != snapshot.open_activity_id:
            return "activity_mismatch"
        error = payload.get("error")
        if not isinstance(error, str) or not error.strip() or len(error) > _MAX_NOTE:
            return "invalid_error"
        if (
            payload.get("now") is not None
            and _int(payload.get("now"), minimum=0, maximum=2**31) is None
        ):
            return "invalid_now"
        return None
    if kind == "cancel":
        if snapshot.phase not in {
            "awaiting_activity",
            "awaiting_retry",
            "awaiting_timer",
            "awaiting_child",
            "awaiting_signal",
        }:
            return "not_cancellable"
        return None
    if kind == "retry_activity":
        if snapshot.phase != "awaiting_retry":
            return "no_retry_pending"
        if payload.get("activity_id") != snapshot.open_activity_id:
            return "activity_mismatch"
        return None
    if kind == "set_timer":
        if snapshot.phase != "ready":
            return "not_ready_for_timer"
        if _id(payload.get("timer_id"), "timer_id") is None:
            return "invalid_timer_id"
        reason = payload.get("wake_reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > _MAX_NOTE:
            return "invalid_wake_reason"
        if _int(payload.get("wake_at"), minimum=0, maximum=2**31) is None:
            return "invalid_wake_at"
        return None
    if kind == "fire_timer":
        if snapshot.phase != "awaiting_timer":
            return "no_open_timer"
        if payload.get("timer_id") != snapshot.open_timer_id:
            return "timer_mismatch"
        return None
    if kind == "await_signal":
        if snapshot.phase != "ready":
            return "not_ready_for_signal_wait"
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > _MAX_ID:
            return "invalid_signal"
        return None
    if kind == "signal":
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > _MAX_ID:
            return "invalid_signal"
        if snapshot.phase != "awaiting_signal":
            return "not_accepting_signal"
        if name != snapshot.waiting_signal:
            return "signal_mismatch"
        if _payload_map(payload.get("payload")) is None:
            return "invalid_payload"
        return None
    if kind == "spawn_child":
        if snapshot.phase != "ready":
            return "not_ready_for_child"
        if _id(payload.get("child_run_id"), "child_run_id") is None:
            return "invalid_child_run_id"
        if payload.get("child_run_id") == snapshot.run_id:
            return "child_is_self"
        return None
    if kind in {"child_completed", "child_failed"}:
        if snapshot.phase != "awaiting_child":
            return "no_open_child"
        if payload.get("child_run_id") != snapshot.open_child_run_id:
            return "child_mismatch"
        return None
    if kind == "compensate":
        if snapshot.phase != "awaiting_compensate":
            return "no_compensate_pending"
        if not snapshot.compensations:
            return "empty_compensate_stack"
        return None
    if kind == "continue_as_new":
        if snapshot.phase != "ready":
            return "not_ready_to_continue"
        if _id(payload.get("new_run_id"), "new_run_id") is None:
            return "invalid_run_id"
        if payload.get("new_run_id") == snapshot.run_id:
            return "continue_is_self"
        goal = payload.get("goal")
        if goal is not None and (
            not isinstance(goal, str) or not goal.strip() or len(goal) > _MAX_GOAL
        ):
            return "invalid_goal"
        return None
    if kind in {"complete", "fail"}:
        if snapshot.phase not in {"ready", "awaiting_signal"}:
            return "not_ready_to_close"
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > _MAX_NOTE:
            return "invalid_reason"
        return None
    return "unknown_command"


def _fold(snapshot: DurableSnapshot, event: DurableEvent) -> DurableSnapshot:
    kind = event.kind
    payload = dict(event.payload)
    history = (*snapshot.history, event)
    if kind == "start":
        return replace(
            snapshot,
            run_id=str(payload["run_id"]),
            goal=str(payload["goal"]),
            phase="ready",
            history=history,
            version=int(payload.get("version") or 1),
            queue=str(payload.get("queue") or "default"),
            priority=int(payload.get("priority") or 0),
            parent_run_id=_id(payload.get("parent_run_id"), "parent")
            if payload.get("parent_run_id")
            else None,
            continued_from=_id(payload.get("continued_from"), "from")
            if payload.get("continued_from")
            else None,
        )
    if kind == "schedule_activity":
        task_ids = snapshot.task_ids
        child_ids = snapshot.child_session_ids
        task_id = payload.get("task_id")
        child = payload.get("child_session_id")
        if isinstance(task_id, str) and task_id and task_id not in task_ids:
            task_ids = (*task_ids, task_id)
        if isinstance(child, str) and child and child not in child_ids:
            child_ids = (*child_ids, child)
        now = payload.get("now")
        scheduled_at = int(now) if isinstance(now, int) and not isinstance(now, bool) else None
        hb = payload.get("heartbeat_timeout_seconds")
        return replace(
            snapshot,
            phase="awaiting_activity",
            open_activity_id=str(payload["activity_id"]),
            open_activity_kind=str(payload["kind"]),
            open_idempotency_key=_id(payload.get("idempotency_key"), "idempotency_key")
            if payload.get("idempotency_key")
            else None,
            activity_attempt=1,
            activity_max_attempts=int(payload.get("max_attempts") or 1),
            activity_backoff_seconds=int(payload.get("backoff_seconds") or 0),
            activity_heartbeat_timeout=int(hb)
            if isinstance(hb, int) and not isinstance(hb, bool)
            else None,
            activity_scheduled_at=scheduled_at,
            last_heartbeat_at=scheduled_at,
            next_retry_at=None,
            history=history,
            task_ids=task_ids,
            child_session_ids=child_ids,
        )
    if kind == "heartbeat":
        return replace(snapshot, last_heartbeat_at=int(payload["at"]), history=history)
    if kind == "complete_activity":
        stack = snapshot.compensations
        compensate_kind = payload.get("compensate_kind")
        if isinstance(compensate_kind, str) and compensate_kind in _ACTIVITY_KINDS:
            stack = (*stack, (str(payload["activity_id"]), compensate_kind))
        keys = snapshot.completed_idempotency_keys
        if snapshot.open_idempotency_key and snapshot.open_idempotency_key not in keys:
            keys = (*keys, snapshot.open_idempotency_key)
        return replace(
            snapshot,
            phase="ready",
            open_activity_id=None,
            open_activity_kind=None,
            open_idempotency_key=None,
            completed_idempotency_keys=keys,
            activity_attempt=0,
            activity_heartbeat_timeout=None,
            last_heartbeat_at=None,
            activity_scheduled_at=None,
            history=history,
            last_error=None,
            compensations=stack,
        )
    if kind == "fail_activity":
        attempt = snapshot.activity_attempt
        max_attempts = snapshot.activity_max_attempts
        now = payload.get("now")
        now_i = int(now) if isinstance(now, int) and not isinstance(now, bool) else None
        if attempt < max_attempts:
            backoff = snapshot.activity_backoff_seconds * (2 ** max(0, attempt - 1))
            next_at = (now_i + backoff) if now_i is not None else 0
            return replace(
                snapshot,
                phase="awaiting_retry",
                next_retry_at=next_at,
                history=history,
                last_error=str(payload["error"]),
            )
        if snapshot.compensations:
            return replace(
                snapshot,
                phase="awaiting_compensate",
                open_activity_id=None,
                open_activity_kind=None,
                history=history,
                last_error=str(payload["error"]),
            )
        return replace(
            snapshot,
            phase="failed",
            open_activity_id=None,
            open_activity_kind=None,
            history=history,
            last_error=str(payload["error"]),
        )
    if kind == "cancel":
        cleared = replace(
            snapshot,
            open_activity_id=None,
            open_activity_kind=None,
            open_idempotency_key=None,
            open_timer_id=None,
            wake_at=None,
            waiting_signal=None,
            open_child_run_id=None,
            next_retry_at=None,
            last_error="cancelled",
            history=history,
        )
        if snapshot.compensations:
            return replace(cleared, phase="awaiting_compensate")
        return replace(cleared, phase="failed")
    if kind == "retry_activity":
        now = payload.get("now")
        now_i = (
            int(now)
            if isinstance(now, int) and not isinstance(now, bool)
            else snapshot.activity_scheduled_at
        )
        return replace(
            snapshot,
            phase="awaiting_activity",
            activity_attempt=snapshot.activity_attempt + 1,
            next_retry_at=None,
            activity_scheduled_at=now_i,
            last_heartbeat_at=now_i,
            history=history,
        )
    if kind == "set_timer":
        return replace(
            snapshot,
            phase="awaiting_timer",
            open_timer_id=str(payload["timer_id"]),
            wake_at=int(payload["wake_at"]),
            history=history,
        )
    if kind == "fire_timer":
        return replace(
            snapshot,
            phase="ready",
            open_timer_id=None,
            wake_at=None,
            history=history,
        )
    if kind == "await_signal":
        return replace(
            snapshot,
            phase="awaiting_signal",
            waiting_signal=str(payload["name"]),
            history=history,
        )
    if kind == "signal":
        raw = payload.get("payload")
        mapped = dict(raw) if isinstance(raw, dict) else {}
        return replace(
            snapshot,
            phase="ready",
            waiting_signal=None,
            last_signal_payload=mapped,
            history=history,
        )
    if kind == "spawn_child":
        child = str(payload["child_run_id"])
        kids = (
            snapshot.child_run_ids
            if child in snapshot.child_run_ids
            else (*snapshot.child_run_ids, child)
        )
        return replace(
            snapshot,
            phase="awaiting_child",
            open_child_run_id=child,
            child_run_ids=kids,
            history=history,
        )
    if kind == "child_completed":
        return replace(
            snapshot,
            phase="ready",
            open_child_run_id=None,
            history=history,
        )
    if kind == "child_failed":
        if snapshot.compensations:
            return replace(
                snapshot,
                phase="awaiting_compensate",
                open_child_run_id=None,
                history=history,
                last_error="child_failed",
            )
        return replace(
            snapshot,
            phase="failed",
            open_child_run_id=None,
            history=history,
            last_error="child_failed",
        )
    if kind == "compensate":
        rest = snapshot.compensations[:-1]
        if rest:
            return replace(snapshot, compensations=rest, history=history)
        return replace(
            snapshot,
            phase="failed",
            compensations=(),
            history=history,
        )
    if kind == "continue_as_new":
        return replace(
            snapshot,
            phase="completed",
            continued_as=str(payload["new_run_id"]),
            history=history,
            last_error=None,
        )
    if kind == "complete":
        return replace(snapshot, phase="completed", history=history, last_error=None)
    if kind == "fail":
        if snapshot.compensations:
            return replace(
                snapshot,
                phase="awaiting_compensate",
                history=history,
                last_error=str(payload["reason"]),
            )
        return replace(
            snapshot,
            phase="failed",
            history=history,
            last_error=str(payload["reason"]),
        )
    return replace(snapshot, history=history)
