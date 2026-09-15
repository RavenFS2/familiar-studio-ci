"""Join session activity to durable tasks without creating another state store."""

import asyncio

from omnigent.server.schemas import ChildSessionSummary
from omnigent.stores.task_store import TaskStore


async def project_child_tasks(
    summaries: list[ChildSessionSummary], task_store: TaskStore | None
) -> list[ChildSessionSummary]:
    if task_store is None:
        return [
            row.model_copy(update={"task_tracking_status": "unavailable"}) for row in summaries
        ]
    tasks = await asyncio.to_thread(
        task_store.current_for_conversations, [row.id for row in summaries]
    )
    result = []
    for summary in summaries:
        task = tasks.get(summary.id)
        tracked = task is not None and not task.is_closed
        status = "tracked" if tracked else "untracked" if summary.busy else "idle"
        changes = {"task_tracking_status": status}
        if task is not None:
            changes.update(
                current_task_id=task.id,
                current_task_status=task.state,
                task_summary=task.goal[:128],
            )
        result.append(summary.model_copy(update=changes))
    return result
