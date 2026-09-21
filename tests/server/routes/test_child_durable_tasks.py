"""The child rail must expose durable work, not a permanently empty task id."""

from pathlib import Path

import httpx
import pytest

from omnigent.server.routes._sessions.helpers import _session_status_cache
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.server.routes.test_delivery_receipts import receipts_app, receipts_client, sessions

__all__ = ["receipts_app", "receipts_client", "sessions"]


@pytest.mark.asyncio
async def test_child_summary_joins_durable_task(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str], db_uri: str, tmp_path: Path
) -> None:
    store = SqlAlchemyTaskStore(db_uri)
    parent = store.create(
        goal="Coordinate project",
        acceptance_kind="artifact",
        acceptance_spec={"path": "project.json"},
        conversation_id=sessions["parent"],
    )
    store.transition(parent.id, "ready")
    store.transition(parent.id, "running")
    task = store.create(
        goal="Implement verified output",
        acceptance_kind="artifact",
        acceptance_spec={"path": "output.txt"},
        conversation_id=sessions["implementer"],
    )
    store.transition(task.id, "ready")
    store.transition(task.id, "running")
    _session_status_cache[sessions["implementer"]] = "running"
    try:
        response = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/child_sessions")
        assert response.status_code == 200
        child = next(
            row for row in response.json()["data"] if row["id"] == sessions["implementer"]
        )
        assert child["current_task_id"] == task.id
        assert child["current_task_status"] == "running"
        assert child["task_summary"] == "Implement verified output"
        assert child["task_tracking_status"] == "tracked"
    finally:
        _session_status_cache.pop(sessions["implementer"], None)


@pytest.mark.asyncio
async def test_busy_child_without_durable_task_is_explicitly_untracked(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    _session_status_cache[sessions["implementer"]] = "running"
    try:
        response = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/child_sessions")
        child = next(
            row for row in response.json()["data"] if row["id"] == sessions["implementer"]
        )
        assert child["busy"] is True
        assert child["current_task_id"] is None
        assert child["task_tracking_status"] == "untracked"
    finally:
        _session_status_cache.pop(sessions["implementer"], None)
