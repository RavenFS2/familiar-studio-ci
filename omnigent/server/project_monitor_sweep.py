"""Drive persisted project queues from durable monitor rows, not owner profiles."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.stores.project_monitor import EMERGENCY_STOPPED, PAUSE_REASONS, ProjectMonitorStore

_logger = logging.getLogger(__name__)


async def sweep_project_monitors(
    store: ProjectMonitorStore, runtime: Any, now: float | None = None
) -> dict[str, str]:
    """Refill every enabled, unpaused monitor once and record what happened.

    A refill outcome that means "nothing will move until a person acts"
    (approval required, delegate policy denied, emergency stop) becomes the
    row's ``paused_reason``; the row is then skipped until ``monitor_resume``.
    One failing project never stops the others.

    :param store: The durable monitor rows.
    :param runtime: The Jarvis runtime adapter (session ACL, governance, app).
    :param now: Injected clock for the tick stamp; ``None`` reads the clock.
    :returns: ``project_session_id -> refill status`` for the rows swept.
    """
    from omnigent.server.project_queue_runtime import refill_monitored_queue

    rows = await asyncio.to_thread(store.list_enabled)
    outcomes: dict[str, str] = {}
    for row in rows:
        if row["paused_reason"]:
            continue
        session_id = row["project_session_id"]
        with workspace_scope(row["workspace_id"]):
            try:
                result = await refill_monitored_queue(runtime, session_id, row["owner_id"])
                status = str(result.get("status", "unavailable"))
            except Exception:
                _logger.exception("Project monitor refill failed for %s", session_id)
                status = "error"
            reason = EMERGENCY_STOPPED if status == "stopped" else status
            if reason in PAUSE_REASONS:
                await asyncio.to_thread(store.pause, session_id, reason, now=now)
            else:
                await asyncio.to_thread(store.record_tick, session_id, status, now=now)
        outcomes[session_id] = status
    return outcomes


def mark_emergency_stopped(conversation_store: Any, session_id: str) -> dict[str, Any] | None:
    """Pause the monitor of a session an emergency stop just latched.

    Best effort on the stop path: a monitor that cannot be marked must never
    abort the stop itself, and a store with no database location (fakes,
    foreign stores) has no rows to mark.

    :param conversation_store: The store whose ``storage_location`` holds the rows.
    :param session_id: The session that was stopped.
    :returns: The paused row, or ``None`` when there was none to pause.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    try:
        return ProjectMonitorStore(location).pause(session_id, EMERGENCY_STOPPED)
    except Exception:
        _logger.exception("Could not mark project monitor %s emergency-stopped", session_id)
        return None
