"""knowledge_library builtin lookup/get/list."""

from __future__ import annotations

import json

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.knowledge_library import KnowledgeLibraryTool


def test_lookup_and_get_roundtrip() -> None:
    tool = KnowledgeLibraryTool()
    ctx = ToolContext(task_id="t", agent_id="omni")
    listed = json.loads(tool.invoke(json.dumps({"action": "list"}), ctx))
    assert listed["ok"] is True
    assert any(g["id"] == "system-design" for g in listed["groups"])
    found = json.loads(
        tool.invoke(
            json.dumps({"action": "lookup", "group": "system-design", "query": "chat websocket"}),
            ctx,
        )
    )
    assert found["cards"][0]["id"] == "system-design/chat"
    got = json.loads(
        tool.invoke(json.dumps({"action": "get", "id": "system-design/chat"}), ctx)
    )
    assert "WebSocket" in got["card"]["summary"]


def test_description_is_agent_invoked() -> None:
    desc = KnowledgeLibraryTool.description()
    assert "YOU call this" in desc
    assert "owner never names" in desc.lower()
