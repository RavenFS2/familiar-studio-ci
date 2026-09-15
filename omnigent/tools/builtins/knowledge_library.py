"""``knowledge_library`` — grouped cards agents look up themselves.

The owner never names this tool. Not a dump of liquidslr/system-design-notes.
"""

from __future__ import annotations

import json
from typing import Any

from omnigent.knowledge.catalog import Card, get_card, list_groups, lookup
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments

_ACTIONS = frozenset({"lookup", "get", "list"})


def _card_dict(card: Card, *, include_summary: bool = True) -> dict[str, Any]:
    body = {
        "id": card.id,
        "group": card.group,
        "title": card.title,
        "tags": list(card.tags),
        "source_repo": card.source_repo,
        "source_sha": card.source_sha,
        "path": card.path,
    }
    if include_summary:
        body["summary"] = card.summary
    return body


class KnowledgeLibraryTool(Tool):
    """Packaged knowledge cards. Orchestrators only."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        return "knowledge_library"

    @classmethod
    def description(cls) -> str:
        return (
            "YOU call this. The owner never names it. Before designing "
            "distributed systems (rate limit, chat, feed, KV, IDs, crawler, "
            "notifications, scale), lookup group=system-design with a short "
            "query from the task. Then get the card id if you need the full "
            "summary. Do not load the whole shelf. Actions: lookup, get, list."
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
                        "query": {"type": "string", "maxLength": 200},
                        "group": {"type": "string", "maxLength": 64},
                        "id": {"type": "string", "maxLength": 128},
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
        if action == "list":
            groups = [
                {"id": g.id, "title": g.title, "cards": len(g.card_ids)}
                for g in list_groups()
            ]
            return json.dumps({"ok": True, "groups": groups})
        if action == "get":
            cid = args.get("id")
            if not isinstance(cid, str) or not cid:
                return json.dumps({"ok": False, "error": "invalid_id"})
            card = get_card(cid)
            if card is None:
                return json.dumps({"ok": False, "error": "not_found", "id": cid})
            return json.dumps({"ok": True, "card": _card_dict(card)})
        query = args.get("query") if isinstance(args.get("query"), str) else ""
        group = args.get("group") if isinstance(args.get("group"), str) else None
        limit = args.get("limit") if isinstance(args.get("limit"), int) else 5
        hits = lookup(query, group=group, limit=limit)
        return json.dumps({"ok": True, "cards": [_card_dict(c) for c in hits]})
