"""``team_learning`` — TeamAI-as-idea store. Orchestrators record and recall.

JSONL at ``.omnigent/learnings.jsonl``. The owner never names this tool.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnigent.orchestration.learning import Learning, parse_learning, recall, validate_record
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments

_ACTIONS = frozenset({"record", "recall", "list"})
_MAX_FILE = 400


def _path(workspace: Path) -> Path:
    return workspace / ".omnigent" / "learnings.jsonl"


def _load(path: Path) -> list[Learning]:
    if not path.is_file():
        return []
    items: list[Learning] = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        item = parse_learning(raw, fallback_id=f"learn-{i}")
        if item is not None:
            items.append(item)
    return items


def _dump_item(item: Learning) -> str:
    return json.dumps(
        {
            "id": item.id,
            "kind": item.kind,
            "summary": item.summary,
            "tags": list(item.tags),
            "source": item.source,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _as_dict(item: Learning) -> dict[str, Any]:
    return {
        "id": item.id,
        "kind": item.kind,
        "summary": item.summary,
        "tags": list(item.tags),
        "source": item.source,
    }


class TeamLearningTool(Tool):
    """Workspace learnings. Injected for orchestrators only."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        return "team_learning"

    @classmethod
    def description(cls) -> str:
        return (
            "YOU call this. The owner never names it. On the first owner-facing "
            "turn, recall with a short query from their message. On friction "
            "(blast_radius deny, cooldown, premature close, child fail, tool "
            "reject) record kind=friction. On a working workaround record "
            "kind=win. Rules the next chair must not violate: kind=rule. "
            "Not teamai-cli. Actions: record, recall, list."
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
                        "kind": {"type": "string", "enum": ["friction", "win", "rule"]},
                        "summary": {"type": "string", "maxLength": 500},
                        "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                        "source": {"type": "string", "maxLength": 64},
                        "query": {"type": "string", "maxLength": 200},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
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
        path = _path(workspace)
        items = _load(path)
        if action == "list":
            return json.dumps({"ok": True, "learnings": [_as_dict(x) for x in items[-50:]]})
        if action == "recall":
            query = args.get("query") if isinstance(args.get("query"), str) else ""
            limit = args.get("limit") if isinstance(args.get("limit"), int) else 5
            hits = recall(items, query, limit=limit)
            return json.dumps({"ok": True, "learnings": [_as_dict(x) for x in hits]})
        err = validate_record(
            kind=args.get("kind"),
            summary=args.get("summary"),
            tags=args.get("tags") or (),
            source=args.get("source") or (ctx.conversation_id or ""),
        )
        if err:
            return json.dumps({"ok": False, "error": err})
        tags = args.get("tags") or ()
        if isinstance(tags, str):
            tags = [tags]
        lid = f"learn-{len(items) + 1}"
        item = Learning(
            id=lid,
            kind=str(args["kind"]),  # type: ignore[arg-type]
            summary=str(args["summary"]).strip(),
            tags=tuple(str(t) for t in tags),
            source=str(args.get("source") or ctx.conversation_id or ""),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        lines = [ln for ln in existing.splitlines() if ln.strip()]
        if len(lines) >= _MAX_FILE:
            lines = lines[-(_MAX_FILE - 1) :]
        lines.append(_dump_item(item))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return json.dumps({"ok": True, "learning": _as_dict(item)})
