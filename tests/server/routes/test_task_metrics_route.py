"""``GET /v1/tasks/metrics`` — the completion metric as a live server fact.

``omnigent.task_metrics`` had a CLI and a green test suite and no runtime
caller (``lint_no_orphan_kernels`` flagged it on the 2026-09-10 tip). This
route is the caller: the same pure report, read from the running server's
store, so the verified/asserted split is visible where the work happens.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_ACCEPTANCE = {"command": "pytest -q"}


@pytest.fixture()
def metrics_app(db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        task_store=SqlAlchemyTaskStore(db_uri),
    )


@pytest_asyncio.fixture()
async def client(metrics_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=metrics_app), base_url="http://test"
    ) as http:
        yield http


def _seed(db_uri: str) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(runner_id="runner_lost")

    verified = tasks.create(
        goal="observed", acceptance_kind="command", acceptance_spec=_ACCEPTANCE
    )
    tasks.transition(verified.id, "ready")
    tasks.transition(verified.id, "running")
    tasks.record_check(verified.id, outcome="passed", provenance="platform_observed")
    tasks.transition(verified.id, "succeeded", terminal_reason="check passed")

    asserted = tasks.create(goal="claimed", acceptance_kind="command", acceptance_spec=_ACCEPTANCE)
    tasks.transition(asserted.id, "ready")
    tasks.transition(asserted.id, "running")
    tasks.record_check(asserted.id, outcome="passed", provenance="agent_reported")
    tasks.transition(asserted.id, "succeeded", terminal_reason="agent said so")

    lost = tasks.create(
        goal="interrupted",
        acceptance_kind="command",
        acceptance_spec=_ACCEPTANCE,
        max_attempts=1,
        conversation_id=conv.id,
    )
    tasks.transition(lost.id, "ready")
    tasks.transition(lost.id, "running")
    tasks.fail_running_tasks_for_runner("runner_lost", reason_code="runner_exited")


@pytest.mark.asyncio
async def test_metrics_report_the_provenance_and_failure_splits(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    _seed(db_uri)

    response = await client.get("/v1/tasks/metrics", params={"days": 1})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["declared"] == 3
    assert body["closed_by_state"] == {"failed": 1, "succeeded": 2}
    assert body["verified_successes"] == 1
    assert body["asserted_successes"] == 1
    assert body["verified_rate"] == 0.5
    assert body["failed_by_cause"] == {"runner_loss": 1}
    assert body["window_days"] == 1
    assert isinstance(body["since"], int)


@pytest.mark.asyncio
async def test_metrics_window_excludes_older_work(client: httpx.AsyncClient, db_uri: str) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    old = tasks.create(
        goal="ancient", acceptance_kind="command", acceptance_spec=_ACCEPTANCE, now=1_000
    )
    assert old.created_at == 1_000

    response = await client.get("/v1/tasks/metrics", params={"days": 7})

    assert response.status_code == 200
    assert response.json()["declared"] == 0


@pytest.mark.asyncio
async def test_metrics_reject_a_non_positive_window(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/tasks/metrics", params={"days": 0})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_metrics_count_open_work_nobody_is_moving(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A task parked in ``ready`` is reported as parked, not merely open."""
    tasks = SqlAlchemyTaskStore(db_uri)
    parked = tasks.create(
        goal="left behind", acceptance_kind="command", acceptance_spec=_ACCEPTANCE
    )
    tasks.transition(parked.id, "ready")

    fresh = await client.get("/v1/tasks/metrics", params={"days": 1})
    stale = await client.get(
        "/v1/tasks/metrics", params={"days": 1, "stalled_after_hours": 0.0001}
    )

    assert fresh.json()["stalled_open"] == 0
    body = stale.json()
    assert body["stalled_open"] == 1
    assert body["stalled_by_state"] == {"ready": 1}
    assert body["stalled_after_s"] == 0
    assert isinstance(body["oldest_open_idle_s"], int)


@pytest.mark.asyncio
async def test_metrics_reject_a_non_positive_stall_threshold(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/tasks/metrics", params={"stalled_after_hours": 0})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_backlog_is_all_time_and_independent_of_throughput_limit(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    import time

    tasks = SqlAlchemyTaskStore(db_uri)
    for index in range(3):
        tasks.create(
            goal=f"old backlog {index}",
            acceptance_kind="command",
            acceptance_spec=_ACCEPTANCE,
            now=int(time.time()) - 30 * 86400,
        )
    tasks.create(goal="recent", acceptance_kind="command", acceptance_spec=_ACCEPTANCE)
    response = await client.get("/v1/tasks/metrics", params={"days": 1, "limit": 1})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["declared"] == 1
    assert body["stalled_open"] == 3
    assert body["stalled_by_state"] == {"draft": 3}
    assert body["attention_required"] == 3
    assert body["backlog_scope"] == "all_time"
    assert body["oldest_open_idle_s"] >= 30 * 86400


@pytest.mark.asyncio
async def test_attention_counts_latest_audit_even_when_task_is_not_stalled(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    for index in range(2):
        task = tasks.create(
            goal=f"audit {index}",
            acceptance_kind="command",
            acceptance_spec=_ACCEPTANCE,
        )
        tasks.record_check(
            task.id,
            outcome="not_evaluated",
            provenance="platform_observed",
            detail={"reconciliation_action": "attention_required"},
        )
    response = await client.get("/v1/tasks/metrics", params={"limit": 1})
    assert response.json()["stalled_open"] == 0
    assert response.json()["attention_required"] == 2


@pytest.mark.asyncio
async def test_command_runner_loss_counts_as_attention_consistently_with_recovery_queue(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    tasks = SqlAlchemyTaskStore(db_uri)
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(runner_id="runner-lost")
    task = tasks.create(
        goal="interrupted command",
        acceptance_kind="command",
        acceptance_spec=_ACCEPTANCE,
        max_attempts=3,
        conversation_id=conversation.id,
    )
    tasks.transition(task.id, "ready")
    tasks.transition(task.id, "running")
    tasks.fail_running_tasks_for_runner("runner-lost", reason_code="runner_exited")

    recovery = await client.get("/v1/tasks/recovery", params={"task_id": task.id})
    metrics = await client.get("/v1/tasks/metrics")

    candidate = recovery.json()["data"][0]
    assert candidate["action"] == "attention_required"
    assert candidate["reason"] == "command_replay_requires_attention"
    assert metrics.json()["attention_required"] == 1
