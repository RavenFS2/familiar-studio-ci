"""``durable_run`` — Temporal-as-idea control plane for orchestrators.

Append-only JSONL under ``.omnigent/durable-runs/<run_id>.jsonl``.
``reconcile`` applies due timers, retries, and heartbeat timeouts using
caller ``now``. No Temporal server.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omnigent.orchestration.durable_run import (
    DurableCommand,
    DurableDecision,
    DurableEvent,
    DurableSnapshot,
    apply_command,
    empty_snapshot,
    reconcile,
    replay,
)
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments
from omnigent.tools.builtins._locked_jsonl import (
    JsonlCorruptionError,
    JsonlStoreError,
    LockedJsonlStore,
    LockedJsonlUpdate,
    PendingTransactionError,
    TransactionJournalError,
)

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_ACTIONS = frozenset(
    {
        "start",
        "schedule_activity",
        "heartbeat",
        "complete_activity",
        "fail_activity",
        "cancel",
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
        "status",
        "query",
        "list",
        "reconcile",
    }
)
_PASSTHROUGH = frozenset(
    {
        "goal",
        "activity_id",
        "kind",
        "task_id",
        "child_session_id",
        "error",
        "timer_id",
        "wake_reason",
        "wake_at",
        "name",
        "reason",
        "payload",
        "max_attempts",
        "backoff_seconds",
        "heartbeat_timeout_seconds",
        "now",
        "at",
        "version",
        "queue",
        "priority",
        "parent_run_id",
        "child_run_id",
        "new_run_id",
        "compensate_kind",
        "continued_from",
        "idempotency_key",
    }
)


def _runs_dir(workspace: Path) -> Path:
    return workspace / ".omnigent" / "durable-runs"


def _run_name(run_id: str) -> str:
    return f"{run_id}.jsonl"


def _reject_malformed_committed_tail(path: Path) -> None:
    """Keep recovery limited to an unterminated final byte tail."""
    if not path.is_file():
        return
    payload = path.read_bytes()
    if not payload.endswith(b"\n"):
        return
    final_line = payload[:-1].rsplit(b"\n", 1)[-1]
    try:
        json.loads(final_line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JsonlCorruptionError("malformed committed durable run record") from exc


def _load_events(records: list[dict[str, Any]]) -> list[DurableEvent]:
    events: list[DurableEvent] = []
    snapshot = empty_snapshot()
    for raw in records:
        kind = raw.get("kind")
        payload = raw.get("payload", {})
        if not isinstance(kind, str) or not isinstance(payload, dict):
            raise JsonlCorruptionError("durable run event has invalid kind or payload")
        event = DurableEvent(seq=raw["seq"], kind=kind, payload=dict(payload))
        decision = apply_command(
            snapshot,
            DurableCommand(kind=kind, payload=payload),  # type: ignore[arg-type]
        )
        if not decision.accepted or decision.snapshot.history[-1] != event:
            raise JsonlCorruptionError("invalid durable run history")
        snapshot = decision.snapshot
        events.append(event)
    return events


def _event_record(event: DurableEvent) -> dict[str, Any]:
    return {"seq": event.seq, "kind": event.kind, "payload": dict(event.payload)}


def _snapshot_dict(snap: DurableSnapshot) -> dict[str, Any]:
    return {
        "run_id": snap.run_id,
        "goal": snap.goal,
        "phase": snap.phase,
        "event_count": len(snap.history),
        "version": snap.version,
        "queue": snap.queue,
        "priority": snap.priority,
        "open_activity_id": snap.open_activity_id,
        "open_activity_kind": snap.open_activity_kind,
        "activity_attempt": snap.activity_attempt,
        "activity_max_attempts": snap.activity_max_attempts,
        "next_retry_at": snap.next_retry_at,
        "wake_at": snap.wake_at,
        "open_timer_id": snap.open_timer_id,
        "waiting_signal": snap.waiting_signal,
        "last_signal_payload": dict(snap.last_signal_payload)
        if snap.last_signal_payload
        else None,
        "last_error": snap.last_error,
        "task_ids": list(snap.task_ids),
        "child_session_ids": list(snap.child_session_ids),
        "parent_run_id": snap.parent_run_id,
        "child_run_ids": list(snap.child_run_ids),
        "open_child_run_id": snap.open_child_run_id,
        "continued_from": snap.continued_from,
        "continued_as": snap.continued_as,
        "compensations": [{"activity_id": a, "kind": k} for a, k in snap.compensations],
        "heartbeat_timeout_seconds": snap.activity_heartbeat_timeout,
        "last_heartbeat_at": snap.last_heartbeat_at,
        "completed_idempotency_keys": list(snap.completed_idempotency_keys),
    }


def _apply(
    update: LockedJsonlUpdate,
    name: str,
    snapshot: DurableSnapshot,
    command: DurableCommand,
) -> DurableDecision:
    decision = apply_command(snapshot, command)
    if decision.accepted:
        update.append(name, _event_record(decision.snapshot.history[-1]))
    return decision


def _drain(
    update: LockedJsonlUpdate,
    name: str,
    snapshot: DurableSnapshot,
    now: int | None,
) -> DurableSnapshot:
    if now is None:
        return snapshot
    current = snapshot
    for _ in range(32):
        due = reconcile(current, now)
        if due is None:
            return current
        decision = _apply(update, name, current, due)
        if not decision.accepted:
            return current
        current = decision.snapshot
    return current


def _storage_failure(exc: JsonlStoreError | OSError) -> str:
    if isinstance(exc, JsonlCorruptionError):
        error = "corrupt_log"
    elif isinstance(exc, PendingTransactionError):
        error = "recovery_required"
    elif isinstance(exc, TransactionJournalError):
        error = "recovery_failed"
    else:
        error = "storage_error"
    return json.dumps({"ok": False, "error": error})


class DurableRunTool(Tool):
    """Workspace-local durable run log. Orchestrators get this via capability plan."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        return "durable_run"

    @classmethod
    def description(cls) -> str:
        return (
            "Temporal-as-idea durable run (no Temporal server): replayable history, "
            "LLM/git activities with retries and heartbeats, timers with wake_at, "
            "owner signals with payload, child runs, continue-as-new, saga "
            "compensations, queue/priority. Pass now (unix seconds) so reconcile "
            "can fire due timers/retries/heartbeat timeouts after a process death. "
            "Actions: start, schedule_activity, heartbeat, complete/fail_activity, "
            "set_timer/fire_timer, await_signal/signal, spawn_child, "
            "child_completed/child_failed, compensate, continue_as_new, "
            "complete/fail, status/query, list, reconcile."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": sorted(_ACTIONS)},
                        "run_id": {"type": "string", "maxLength": 64},
                        "goal": {"type": "string", "maxLength": 4000},
                        "activity_id": {"type": "string", "maxLength": 64},
                        "kind": {
                            "type": "string",
                            "enum": ["llm", "git", "review", "shell", "other"],
                        },
                        "task_id": {"type": "string", "maxLength": 64},
                        "child_session_id": {"type": "string", "maxLength": 64},
                        "error": {"type": "string", "maxLength": 2000},
                        "timer_id": {"type": "string", "maxLength": 64},
                        "wake_reason": {"type": "string", "maxLength": 2000},
                        "wake_at": {"type": "integer", "minimum": 0},
                        "now": {"type": "integer", "minimum": 0},
                        "at": {"type": "integer", "minimum": 0},
                        "name": {"type": "string", "maxLength": 64},
                        "reason": {"type": "string", "maxLength": 2000},
                        "payload": {"type": "object"},
                        "max_attempts": {"type": "integer", "minimum": 1, "maximum": 20},
                        "backoff_seconds": {"type": "integer", "minimum": 0},
                        "heartbeat_timeout_seconds": {"type": "integer", "minimum": 1},
                        "version": {"type": "integer", "minimum": 1},
                        "queue": {"type": "string", "maxLength": 64},
                        "priority": {"type": "integer", "minimum": 0, "maximum": 9},
                        "parent_run_id": {"type": "string", "maxLength": 64},
                        "child_run_id": {"type": "string", "maxLength": 64},
                        "new_run_id": {"type": "string", "maxLength": 64},
                        "compensate_kind": {
                            "type": "string",
                            "enum": ["llm", "git", "review", "shell", "other"],
                        },
                        "continued_from": {"type": "string", "maxLength": 64},
                        "idempotency_key": {"type": "string", "maxLength": 64},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        args, error = parse_json_object_arguments(arguments)
        if error is not None:
            return json.dumps({"ok": False, "error": error})
        assert args is not None
        action = args.get("action")
        if action not in _ACTIONS:
            return json.dumps({"ok": False, "error": "invalid_action"})
        if ctx.workspace is None:
            return json.dumps({"ok": False, "error": "workspace_required"})
        workspace = ctx.workspace.expanduser().resolve()
        store = LockedJsonlStore(_runs_dir(workspace))
        now = args.get("now")
        now_i = now if isinstance(now, int) and not isinstance(now, bool) else None

        try:
            if action == "list":
                return self._list(store, args.get("queue"))

            run_id = args.get("run_id")
            if action == "reconcile" and (run_id is None or run_id == ""):
                if now_i is None:
                    return json.dumps({"ok": False, "error": "now_required"})
                with store.update() as update:
                    snaps = self._drain_all(store, update, now_i)
                return json.dumps({"ok": True, "runs": [_snapshot_dict(s) for s in snaps]})

            if not isinstance(run_id, str) or _RUN_ID_RE.match(run_id) is None:
                return json.dumps({"ok": False, "error": "invalid_run_id"})
            name = _run_name(run_id)

            if action in {"status", "query"}:
                events = _load_events(store.read(name))
                snapshot = replay(events) if events else empty_snapshot()
                if snapshot.phase == "empty":
                    return json.dumps({"ok": False, "error": "not_found", "run_id": run_id})
                return json.dumps({"ok": True, "snapshot": _snapshot_dict(snapshot)})

            if action == "reconcile" and now_i is None:
                return json.dumps({"ok": False, "error": "now_required"})

            with store.update() as update:
                _reject_malformed_committed_tail(store.folder / name)
                events = _load_events(update.read(name))
                snapshot = replay(events) if events else empty_snapshot()
                if action != "start":
                    snapshot = _drain(update, name, snapshot, now_i)

                if action == "reconcile":
                    if snapshot.phase == "empty":
                        return json.dumps({"ok": False, "error": "not_found", "run_id": run_id})
                    return json.dumps({"ok": True, "snapshot": _snapshot_dict(snapshot)})

                payload = {
                    key: value
                    for key, value in args.items()
                    if key in _PASSTHROUGH and value is not None
                }
                payload["run_id"] = run_id
                if action == "continue_as_new":
                    return self._continue_as_new(
                        store,
                        update,
                        name,
                        run_id,
                        snapshot,
                        payload,
                        args,
                    )

                decision = _apply(
                    update,
                    name,
                    snapshot,
                    DurableCommand(kind=action, payload=payload),  # type: ignore[arg-type]
                )
                if not decision.accepted:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": decision.reason,
                            "snapshot": _snapshot_dict(decision.snapshot),
                        }
                    )
                return json.dumps({"ok": True, "snapshot": _snapshot_dict(decision.snapshot)})
        except (JsonlStoreError, OSError) as exc:
            return _storage_failure(exc)

    def _continue_as_new(
        self,
        store: LockedJsonlStore,
        update: LockedJsonlUpdate,
        name: str,
        run_id: str,
        snapshot: DurableSnapshot,
        payload: dict[str, Any],
        args: dict[str, Any],
    ) -> str:
        decision = apply_command(
            snapshot,
            DurableCommand(kind="continue_as_new", payload=payload),
        )
        if not decision.accepted:
            return json.dumps(
                {
                    "ok": False,
                    "error": decision.reason,
                    "snapshot": _snapshot_dict(decision.snapshot),
                }
            )

        new_id = str(args["new_run_id"])
        new_name = _run_name(new_id)
        if (store.folder / new_name).exists():
            return json.dumps({"ok": False, "error": "new_run_exists"})

        start = apply_command(
            empty_snapshot(),
            DurableCommand(
                kind="start",
                payload={
                    "run_id": new_id,
                    "goal": args.get("goal") or snapshot.goal,
                    "version": snapshot.version,
                    "queue": snapshot.queue,
                    "priority": snapshot.priority,
                    "continued_from": run_id,
                },
            ),
        )
        if not start.accepted:
            return json.dumps({"ok": False, "error": start.reason})

        update.write_many(
            {
                name: [_event_record(event) for event in decision.snapshot.history],
                new_name: [_event_record(event) for event in start.snapshot.history],
            }
        )
        return json.dumps(
            {
                "ok": True,
                "snapshot": _snapshot_dict(decision.snapshot),
                "continued": _snapshot_dict(start.snapshot),
            }
        )

    def _list(self, store: LockedJsonlStore, queue: Any) -> str:
        rows: list[dict[str, Any]] = []
        for records in store.read_all().values():
            snap = replay(_load_events(records))
            if snap.phase == "empty":
                continue
            if isinstance(queue, str) and queue and snap.queue != queue:
                continue
            rows.append(
                {
                    "run_id": snap.run_id,
                    "phase": snap.phase,
                    "queue": snap.queue,
                    "priority": snap.priority,
                    "goal": snap.goal,
                    "wake_at": snap.wake_at,
                    "waiting_signal": snap.waiting_signal,
                }
            )
        rows.sort(key=lambda row: (-int(row["priority"]), str(row["run_id"])))
        return json.dumps({"ok": True, "runs": rows})

    def _drain_all(
        self,
        store: LockedJsonlStore,
        update: LockedJsonlUpdate,
        now: int,
    ) -> list[DurableSnapshot]:
        snaps: list[DurableSnapshot] = []
        for path in sorted(store.folder.glob("*.jsonl")):
            name = path.name
            _reject_malformed_committed_tail(path)
            snap = replay(_load_events(update.read(name)))
            snap = _drain(update, name, snap, now)
            if snap.phase != "empty":
                snaps.append(snap)
        return snaps
