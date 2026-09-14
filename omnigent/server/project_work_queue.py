"""Queue operations reuse the governance route's authenticated session boundary."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException

from omnigent.orchestration.project_work_queue import QueueError
from omnigent.stores.project_governance_store import ProjectGovernanceStore
from omnigent.stores.project_work_queue import ProjectWorkQueueStore


def queue_view(graph: dict | None, payload: dict) -> dict | None:
    """Bound routine tool responses; exact assignments require an explicit node read."""
    if graph is None:
        return None
    if "node_id" in payload:
        if (
            set(payload) != {"node_id"}
            or not isinstance(payload["node_id"], str)
            or payload["node_id"] not in graph["nodes"]
        ):
            raise QueueError("Unknown queue node")
        return {"id": graph["id"], "node": graph["nodes"][payload["node_id"]]}
    offset = payload.get("offset", 0)
    if set(payload) - {"offset"} or type(offset) is not int or offset < 0:
        raise QueueError("queue_read accepts a nonnegative offset or node_id")
    nodes = list(graph["nodes"].items())
    fields = {"id", "member_id", "task_id", "state", "reservation_id", "session_id", "reason"}
    return {
        "id": graph["id"],
        "paused": graph["paused"],
        "blocked_reason": graph.get("blocked_reason"),
        "parent_task_id": graph["parent_task_id"],
        "total": len(nodes),
        "offset": offset,
        "has_more": offset + 10 < len(nodes),
        "nodes": {
            key: {field: value for field, value in node.items() if field in fields}
            for key, node in nodes[offset : offset + 10]
        },
    }


async def manage_queue(
    governance: ProjectGovernanceStore,
    actor: str,
    state: dict | None,
    action: str,
    payload: dict,
    expected_revision: int,
) -> dict:
    if state is None or state["root_session_id"] != actor:
        raise HTTPException(403, "Only the project chair may operate its queue")
    store = ProjectWorkQueueStore(governance.storage_location)
    try:
        if action == "queue_publish":
            if set(payload) != {"nodes"}:
                raise QueueError("queue_publish requires only nodes")
            graph = await asyncio.to_thread(
                store.publish, actor, payload["nodes"], expected_revision=expected_revision
            )
            return {"queue": queue_view(graph, {})}
        if action == "queue_begin":
            if set(payload) != {"reservation_id"} or not isinstance(
                payload["reservation_id"], str
            ):
                raise QueueError("queue_begin requires reservation_id")
            updated = await asyncio.to_thread(store.begin, actor, payload["reservation_id"])
            from omnigent.orchestration.project_governance import view

            return view(updated, actor)
        if action == "queue_pause":
            if set(payload) != {"paused"}:
                raise QueueError("queue_pause requires paused")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(store.pause, actor, payload["paused"]), {}
                )
            }
        if action == "queue_read":
            queue_id = payload.get("queue_id")
            if queue_id is not None and not isinstance(queue_id, str):
                raise QueueError("queue_id must be a string")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(store.read, actor, queue_id),
                    {k: v for k, v in payload.items() if k != "queue_id"},
                )
            }
        if payload:
            raise QueueError("Unexpected queue payload; lifecycle evidence is server-owned")
        if action == "queue_claim":
            return {"claim": await asyncio.to_thread(store.claim, actor)}
        if action == "queue_retire":
            return {"queue": queue_view(await asyncio.to_thread(store.retire, actor), {})}
        if action == "queue_observe":
            return {"queue": queue_view(await asyncio.to_thread(store.observe, actor), {})}
        raise QueueError("Unknown queue action")
    except QueueError as exc:
        raise HTTPException(409, str(exc)) from exc
