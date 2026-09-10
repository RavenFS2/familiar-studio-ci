"""Runner adapter for workspace-local orchestration builtins."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.durable_run import DurableRunTool
from omnigent.tools.builtins.mission_run import MissionRunTool

_TOOLS = {
    DurableRunTool.name(): DurableRunTool,
    MissionRunTool.name(): MissionRunTool,
}


async def execute_local_orchestration_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    workspace: Path | None,
) -> str:
    """Invoke a durable/mission builtin with the runner's resolved context."""
    tool = _TOOLS[tool_name]()
    context = ToolContext(
        task_id=task_id or tool.name(),
        agent_id=agent_id or tool.name(),
        workspace=workspace,
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), context)
