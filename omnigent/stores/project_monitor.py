"""Durable project monitoring rows, independent of any owner's profile blob.

Until 2026-09-15 a project queue was observed only while it appeared in the
``projects[]`` list of an active, unpaused Jarvis profile; every pause the
refill applied (approval required, delegate policy denied, emergency stop)
was silent and nothing ever lifted it. These rows make monitoring a property
of the project root and record why a monitor is held, so the sweep can skip
it and the owner can see and clear it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from omnigent.db.db_models import current_workspace_id
from omnigent.db.durability_models import SqlProjectMonitor
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker

APPROVAL_REQUIRED = "approval_required"
POLICY_DENIED = "policy_denied"
EMERGENCY_STOPPED = "emergency_stopped"
PAUSE_REASONS = frozenset({APPROVAL_REQUIRED, POLICY_DENIED, EMERGENCY_STOPPED})


def _row_dict(row: SqlProjectMonitor) -> dict[str, Any]:
    return {
        "workspace_id": row.workspace_id,
        "project_session_id": row.project_session_id,
        "owner_id": row.owner_id,
        "enabled": bool(row.enabled),
        "paused_reason": row.paused_reason,
        "last_tick_at": row.last_tick_at,
        "last_outcome": row.last_outcome,
        "revision": row.revision,
    }


class ProjectMonitorStore:
    """Rows are created where a project starts being worked, paused with a reason,
    and re-armed only by an explicit ``monitor_resume``."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location), query_name_prefix="omnigent.project_monitor"
        )

    @staticmethod
    def upsert_enabled_row(
        session: Any, project_session_id: str, owner_id: str | None = None
    ) -> dict[str, Any]:
        """Enable monitoring inside a caller-owned transaction.

        Re-enabling never clears ``paused_reason``: a queue republished while
        the monitor is emergency-stopped stays stopped until an explicit resume.
        """
        row = session.get(SqlProjectMonitor, (current_workspace_id(), project_session_id))
        if row is None:
            row = SqlProjectMonitor(
                workspace_id=current_workspace_id(),
                project_session_id=project_session_id,
                owner_id=owner_id,
                enabled=True,
                paused_reason=None,
                last_tick_at=None,
                last_outcome=None,
                revision=0,
            )
            session.add(row)
        else:
            changed = False
            if not row.enabled:
                row.enabled, changed = True, True
            if owner_id is not None and row.owner_id != owner_id:
                row.owner_id, changed = owner_id, True
            if changed:
                row.revision += 1
        session.flush()
        return _row_dict(row)

    def upsert_enabled(
        self, project_session_id: str, owner_id: str | None = None
    ) -> dict[str, Any]:
        with self._session("upsert") as session:
            return self.upsert_enabled_row(session, project_session_id, owner_id)

    def get(self, project_session_id: str) -> dict[str, Any] | None:
        with self._session("get") as session:
            row = session.get(SqlProjectMonitor, (current_workspace_id(), project_session_id))
            return _row_dict(row) if row is not None else None

    def _update(
        self, project_session_id: str, change: Callable[[SqlProjectMonitor], None]
    ) -> dict[str, Any] | None:
        with self._session("update") as session:
            row = session.get(SqlProjectMonitor, (current_workspace_id(), project_session_id))
            if row is None:
                return None
            change(row)
            row.revision += 1
            session.flush()
            return _row_dict(row)

    def pause(
        self, project_session_id: str, reason: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        """Hold the monitor and record why; only :meth:`resume` lifts it."""
        if reason not in PAUSE_REASONS:
            raise ValueError(f"unknown monitor pause reason {reason!r}")
        stamp = time.time() if now is None else now

        def change(row: SqlProjectMonitor) -> None:
            row.paused_reason = reason
            row.last_tick_at = stamp
            row.last_outcome = reason

        return self._update(project_session_id, change)

    def resume(
        self, project_session_id: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        stamp = time.time() if now is None else now

        def change(row: SqlProjectMonitor) -> None:
            row.paused_reason = None
            row.enabled = True
            row.last_tick_at = stamp
            row.last_outcome = "resumed"

        return self._update(project_session_id, change)

    def disable(self, project_session_id: str) -> dict[str, Any] | None:
        return self._update(project_session_id, lambda row: setattr(row, "enabled", False))

    def record_tick(
        self, project_session_id: str, outcome: str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        stamp = time.time() if now is None else now

        def change(row: SqlProjectMonitor) -> None:
            row.last_tick_at = stamp
            row.last_outcome = str(outcome)[:64]

        return self._update(project_session_id, change)

    def list_enabled(self) -> list[dict[str, Any]]:
        """Privileged sweep enumeration across every workspace; never a public API."""
        with self._session("list_enabled") as session:
            rows = session.scalars(
                select(SqlProjectMonitor)
                .where(SqlProjectMonitor.enabled.is_(True))
                .order_by(SqlProjectMonitor.workspace_id, SqlProjectMonitor.project_session_id)
            )
            return [_row_dict(row) for row in rows]
