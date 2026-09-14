"""Runner adapter for workspace-local orchestration builtins."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.durable_run import DurableRunTool
from omnigent.tools.builtins.knowledge_library import KnowledgeLibraryTool
from omnigent.tools.builtins.mission_run import MissionRunTool
from omnigent.tools.builtins.task_recover import TaskRecoverTool
from omnigent.tools.builtins.team_learning import TeamLearningTool

_TOOLS = {
    DurableRunTool.name(): DurableRunTool,
    MissionRunTool.name(): MissionRunTool,
    KnowledgeLibraryTool.name(): KnowledgeLibraryTool,
    TeamLearningTool.name(): TeamLearningTool,
    TaskRecoverTool.name(): TaskRecoverTool,
}

#: Names this module dispatches, for the runner's routing tables. Derived from
#: the map above so a tool added there cannot be left out of the routing that
#: reaches it — the two drifted apart once already during integration.
LOCAL_ORCHESTRATION_TOOL_NAMES = frozenset(_TOOLS)


async def execute_local_orchestration_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    workspace: Path | None,
    server_client: httpx.AsyncClient | None = None,
) -> str:
    """Invoke a durable/mission builtin with the runner's resolved context."""
    tool = _TOOLS[tool_name]()
    if tool_name == "task_recover":
        from omnigent.runner.task_recovery import recover_task

        if server_client is None or conversation_id is None:
            return json.dumps({"status": "attention_required", "reason": "session_unavailable"})
        return await recover_task(
            args,
            server_client=server_client,
            conversation_id=conversation_id,
            workspace=workspace,
        )
    if tool_name == "mission_run" and args.get("action") == "end_mission":
        from omnigent.runner.mission_evidence import load_receipt_facts

        if server_client is None:
            return json.dumps({"ok": False, "error": "mission_evidence_unavailable"})
        try:
            facts = await load_receipt_facts(args.get("receipts"), server_client)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return json.dumps({"ok": False, "error": "mission_evidence_unavailable"})
        tool = MissionRunTool(receipt_facts=facts)
    context = ToolContext(
        task_id=task_id or tool.name(),
        agent_id=agent_id or tool.name(),
        workspace=workspace,
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), context)
