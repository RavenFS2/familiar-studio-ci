"""Owner-visible monitor state and the only path that re-arms a paused monitor."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException

from omnigent.orchestration.project_work_queue import QueueError
from omnigent.server.emergency_stop import EmergencyStopError, require_tree_running
from omnigent.stores.project_monitor import ProjectMonitorStore


async def manage_monitor(
    governance: Any,
    conversation_store: Any,
    conv: Any,
    state: dict[str, Any] | None,
    action: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Serve ``monitor_read`` and ``monitor_resume`` for the project root only.

    :param governance: The governance store; its location also holds monitor rows.
    :param conversation_store: Used for the emergency-stop guard on resume.
    :param conv: The authenticated calling session.
    :param state: The project's governance state, or ``None`` when unmanaged.
    :param action: ``monitor_read`` or ``monitor_resume``.
    :param payload: Must be empty; monitor actions carry no arguments.
    :returns: ``{"monitor": row}`` plus, on resume, the unpaused queue view.
    """
    if state is None:
        raise HTTPException(404, "Session has no project organization")
    if state["root_session_id"] != conv.id or conv.parent_conversation_id is not None:
        raise HTTPException(403, "Only the project root may operate its monitor")
    if payload:
        raise HTTPException(422, "Monitor actions take no payload")
    monitors = ProjectMonitorStore(governance.storage_location)
    if action == "monitor_read":
        return {"monitor": await asyncio.to_thread(monitors.get, conv.id)}
    if action != "monitor_resume":
        raise HTTPException(409, "Unknown monitor action")
    try:
        await asyncio.to_thread(require_tree_running, conversation_store, conv.id)
    except EmergencyStopError as exc:
        # Re-arming a stopped tree is the confirmed emergency restart's job.
        raise HTTPException(409, "Project is stopped; confirm an emergency restart first") from exc
    row = await asyncio.to_thread(monitors.resume, conv.id)
    if row is None:
        row = await asyncio.to_thread(monitors.upsert_enabled, conv.id)
    queue = None
    if state.get("work_queue"):
        from omnigent.server.project_work_queue import queue_view
        from omnigent.stores.project_work_queue import ProjectWorkQueueStore

        try:
            graph = await asyncio.to_thread(
                ProjectWorkQueueStore(governance.storage_location).pause, conv.id, False
            )
        except QueueError as exc:
            raise HTTPException(409, str(exc)) from exc
        queue = queue_view(graph, {})
    return {"monitor": row, "queue": queue}
