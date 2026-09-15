"""Resume/refill persisted project queues on the existing Jarvis observation cadence."""

from __future__ import annotations

import asyncio
import json

import httpx
from fastapi import HTTPException
from starlette.requests import Request


async def refill_project_queue(runtime, profile: dict, project: dict) -> dict:
    from omnigent.orchestration.project_work_queue import all_queue_nodes
    from omnigent.server.emergency_stop import EmergencyStopError, require_tree_running
    from omnigent.server.routes._sessions.orchestration import _handle_mcp_tools_call

    fresh = await asyncio.to_thread(
        runtime.store.get_for_session, profile["owner_id"], profile["session_id"]
    )
    if (
        not isinstance(fresh, dict)
        or fresh.get("paused")
        or fresh.get("active") is False
        or not any(p.get("session_id") == project["session_id"] for p in fresh.get("projects", []))
    ):
        return {"status": "paused_or_untracked"}
    if not await runtime.can_access(fresh, project):
        return {"status": "access_revoked"}
    state = await asyncio.to_thread(runtime.governance.get_for_session, project["session_id"])
    graph = state.get("work_queue") if isinstance(state, dict) else None
    if (
        not isinstance(graph, dict)
        or graph["paused"]
        or not (
            any(
                n["state"] in {"queued", "claimed", "launching", "bound", "running", "uncertain"}
                for n in all_queue_nodes(graph).values()
            )
            or any(item["state"] == "queued" for item in graph.get("integration_queue", []))
        )
    ):
        return {"status": "no_active_queue"}
    if runtime.app is None or not getattr(runtime.app.state, "agent_store", None):
        return {"status": "missing_dependency"}
    try:
        await asyncio.to_thread(require_tree_running, runtime.conversations, project["session_id"])
    except EmergencyStopError:
        return {"status": "stopped"}
    request = Request(
        {
            "type": "http",
            "app": runtime.app,
            "method": "POST",
            "scheme": "http",
            "path": f"/v1/sessions/{project['session_id']}/mcp",
            "query_string": b"",
            "headers": [],
            "server": ("127.0.0.1", 0),
            "client": ("127.0.0.1", 0),
        }
    )
    # Use the same policy/approval broker as ordinary tool calls. Never bypass
    # TOOL_CALL/TOOL_RESULT policy or synthesize an approval on a metadata tick.
    try:
        response = await _handle_mcp_tools_call(
            "project-queue",
            project["session_id"],
            {"name": "project_manage", "arguments": {"action": "queue_run"}},
            runtime.conversations,
            runtime.app.state.agent_store,
            runtime.runner_router,
            actor={"run_as": fresh["owner_id"]},
            request=request,
        )
        data = json.loads(bytes(response.body))
    except (httpx.HTTPError, HTTPException, OSError, ValueError):
        # The request may have reached the runner. Persisted claims remain the
        # only authority on the next tick; no launch is retried here.
        return {"status": "unavailable"}
    if not isinstance(data, dict) or not isinstance(data.get("result", {}), dict):
        return {"status": "unavailable"}
    result = data.get("result", {})
    if result.get("input_required"):
        from omnigent.stores.project_work_queue import ProjectWorkQueueStore

        await asyncio.to_thread(
            ProjectWorkQueueStore(runtime.governance.storage_location).pause,
            project["session_id"],
            True,
        )
        return {"status": "approval_required"}
    return {"status": "unavailable" if data.get("error") or result.get("isError") else "checked"}
