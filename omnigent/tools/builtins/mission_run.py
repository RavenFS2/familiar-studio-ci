"""``mission_run`` — Zenith-as-idea mission control for orchestrators.

JSONL under ``.omnigent/missions/<mission_id>.jsonl``. No Zenith CLI.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from omnigent.orchestration.mission import (
    MissionCommand,
    MissionEvent,
    MissionSnapshot,
    apply_command,
    close_blocked_reason,
    empty_snapshot,
    replay,
    runnable_task_ids,
    worker_tool_forbidden,
)
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments
from omnigent.tools.builtins._locked_jsonl import (
    JsonlCorruptionError,
    JsonlStoreError,
    LockedJsonlStore,
)

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_ACTIONS = frozenset(
    {
        "start",
        "add_assertion",
        "submit_plan",
        "start_task",
        "end_task",
        "raise_attention",
        "decide",
        "patch",
        "submit_terminal_review",
        "end_mission",
        "abort",
        "status",
        "inspect",
    }
)


def _dir(workspace: Path) -> Path:
    return workspace / ".omnigent" / "missions"


def _path(workspace: Path, mission_id: str) -> Path:
    return _dir(workspace) / f"{mission_id}.jsonl"


def _replay_records(records: list[dict[str, Any]]) -> MissionSnapshot:
    """Validate persisted events through the same reducer used as live commands."""
    snapshot = empty_snapshot()
    events: list[MissionEvent] = []
    for record in records:
        kind = record.get("kind")
        payload = record.get("payload")
        if not isinstance(kind, str) or kind not in _ACTIONS - {"status", "inspect"}:
            raise JsonlCorruptionError(f"invalid mission event kind: {kind!r}")
        if not isinstance(payload, dict):
            raise JsonlCorruptionError("mission event payload must be an object")
        decision = apply_command(
            snapshot,
            MissionCommand(kind=kind, payload=payload),  # type: ignore[arg-type]
        )
        if not decision.accepted:
            raise JsonlCorruptionError(
                f"mission event {record['seq']} refused during replay: {decision.reason}"
            )
        snapshot = decision.snapshot
        events.append(snapshot.history[-1])
    return replay(events) if events else empty_snapshot()


def _event_record(event: MissionEvent) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "kind": event.kind,
        "payload": dict(event.payload),
    }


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
        raise JsonlCorruptionError("malformed committed mission record") from exc


def _store_error(exc: JsonlStoreError | OSError) -> str:
    error = (
        "mission_log_corrupt"
        if isinstance(exc, JsonlCorruptionError)
        else "mission_log_unavailable"
    )
    return json.dumps({"ok": False, "error": error})


def _snap(s: MissionSnapshot) -> dict[str, Any]:
    return {
        "mission_id": s.mission_id,
        "goal": s.goal,
        "phase": s.phase,
        "assertions": list(s.assertions),
        "assertion_status": dict(s.assertion_status),
        "tasks": [
            {
                "id": t.id,
                "type": t.type,
                "targets": list(t.targets),
                "skill": t.skill,
                "depends_on": list(t.depends_on),
                "status": s.task_status.get(t.id, "pending"),
            }
            for t in s.tasks
        ],
        "runnable": list(runnable_task_ids(s)),
        "attention": [
            {"id": a.id, "kind": a.kind, "task_id": a.task_id, "report": a.report}
            for a in s.attention
        ],
        "close_blocked": close_blocked_reason(s),
        "terminal_review_done": s.terminal_review_done,
        "last_error": s.last_error,
        "event_count": len(s.history),
        "verified_receipts": next(
            (
                list(e.payload.get("verified_receipts", []))
                for e in reversed(s.history)
                if e.kind == "end_mission"
            ),
            [],
        ),
    }


class MissionRunTool(Tool):
    """Workspace-local mission log. Orchestrators get this via capability plan."""

    def __init__(
        self,
        config: dict[str, str] | None = None,
        *,
        receipt_facts: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] | None = None,
    ) -> None:
        self._config = config or {}
        self._receipt_facts = receipt_facts

    @classmethod
    def name(cls) -> str:
        return "mission_run"

    @classmethod
    def description(cls) -> str:
        return (
            "Zenith-as-idea mission (not the Zenith CLI): contract assertions, "
            "work/validate/gate tasks, blocking attention, structured patch, "
            "and refuse end_mission while work is runnable or attention is open. "
            "Fixes WHOCPA premature-close. Workers must not receive this tool."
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
                        "mission_id": {"type": "string", "maxLength": 64},
                        "goal": {"type": "string", "maxLength": 4000},
                        "id": {"type": "string", "maxLength": 64},
                        "tasks": {"type": "array"},
                        "task_id": {"type": "string", "maxLength": 64},
                        "done": {"type": "boolean"},
                        "report": {"type": "string", "maxLength": 4000},
                        "request_attention": {"type": "boolean"},
                        "items": {"type": "array"},
                        "kind": {"type": "string"},
                        "item_id": {"type": "string"},
                        "action_decision": {"type": "string"},
                        "add": {"type": "array"},
                        "cancel": {"type": "array"},
                        "supersede": {"type": "object"},
                        "reason": {"type": "string", "maxLength": 4000},
                        "tool_name": {"type": "string"},
                        "receipts": {
                            "type": "array",
                            "maxItems": 100,
                            "description": (
                                "For end_mission: one succeeded artifact task_check receipt "
                                "per assertion. Current bytes must match the observed hash; "
                                "same session required."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "assertion_id": {"type": "string"},
                                    "task_id": {"type": "string"},
                                    "check_id": {"type": "string"},
                                },
                                "required": ["assertion_id", "task_id", "check_id"],
                                "additionalProperties": False,
                            },
                        },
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
        if action == "inspect" and isinstance(args.get("tool_name"), str):
            return json.dumps(
                {
                    "ok": True,
                    "worker_forbidden": worker_tool_forbidden(str(args["tool_name"])),
                }
            )
        if ctx.workspace is None:
            return json.dumps({"ok": False, "error": "workspace_required"})
        workspace = ctx.workspace.expanduser().resolve()
        mission_id = args.get("mission_id")
        if not isinstance(mission_id, str) or _ID_RE.match(mission_id) is None:
            return json.dumps({"ok": False, "error": "invalid_mission_id"})
        path = _path(workspace, mission_id)
        if path.resolve().parent != _dir(workspace).resolve():
            return json.dumps({"ok": False, "error": "invalid_mission_id"})
        store = LockedJsonlStore(_dir(workspace))
        if action in {"status", "inspect"}:
            try:
                snapshot = _replay_records(store.read(path.name))
            except (JsonlStoreError, OSError) as exc:
                return _store_error(exc)
            if snapshot.phase == "empty":
                return json.dumps({"ok": False, "error": "not_found"})
            return json.dumps({"ok": True, "snapshot": _snap(snapshot)})
        payload = {
            key: value
            for key, value in args.items()
            if key not in {"action", "action_decision"} and value is not None
        }
        if action == "decide":
            payload["action"] = args.get("action_decision")
        try:
            with store.update() as update:
                _reject_malformed_committed_tail(path)
                records = update.read(path.name)
                snapshot = _replay_records(records)
                if action == "end_mission" and close_blocked_reason(snapshot) is None:
                    from omnigent.runner.mission_evidence import verify_receipts

                    try:
                        payload["verified_receipts"] = verify_receipts(
                            snapshot.assertions,
                            args.get("receipts"),
                            self._receipt_facts,
                            workspace=workspace,
                            conversation_id=ctx.conversation_id,
                        )
                    except (ValueError, OSError) as exc:
                        return json.dumps(
                            {"ok": False, "error": str(exc), "snapshot": _snap(snapshot)}
                        )
                decision = apply_command(
                    snapshot,
                    MissionCommand(kind=action, payload=payload),  # type: ignore[arg-type]
                )
                if not decision.accepted:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": decision.reason,
                            "details": list(decision.details),
                            "snapshot": _snap(decision.snapshot),
                        }
                    )
                update.write(
                    path.name,
                    [*records, _event_record(decision.snapshot.history[-1])],
                )
        except (JsonlStoreError, OSError) as exc:
            return _store_error(exc)
        return json.dumps({"ok": True, "snapshot": _snap(decision.snapshot)})
