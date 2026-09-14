"""Durable tasks survive transport drops and close on proven runner death."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.host.frames import HostHelloFrame, decode_host_frame
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.routes import host_tunnel, runner_tunnel, sessions
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_HOST = "a" * 32
_OTHER_HOST = "b" * 32


@pytest.fixture()
def recovery_app(db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Capture the real application's lifecycle callbacks around real stores."""
    callbacks: dict[str, Any] = {}
    host_factory = host_tunnel.create_host_tunnel_router
    runner_factory = runner_tunnel.create_runner_tunnel_router

    def hosts(*args: Any, **kwargs: Any) -> Any:
        callbacks.update({key: value for key, value in kwargs.items() if key.startswith("on_")})
        return host_factory(*args, **kwargs)

    def runners(*args: Any, **kwargs: Any) -> Any:
        callbacks.update({key: value for key, value in kwargs.items() if key.startswith("on_")})
        return runner_factory(*args, **kwargs)

    monkeypatch.setattr(host_tunnel, "create_host_tunnel_router", hosts)
    monkeypatch.setattr("omnigent.server.app.create_runner_tunnel_router", runners)
    conversations = SqlAlchemyConversationStore(db_uri)
    tasks = SqlAlchemyTaskStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        task_store=tasks,
        host_store=HostStore(db_uri),
    )
    app.state.host_registry.register(
        _HOST,
        SimpleNamespace(),
        HostHelloFrame(version="1", frame_protocol_version=1, name="host"),
        owner=None,
    )
    # Live-state writes must finish before the db_uri fixture disposes its engine.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="recovery-live-state") as executor:
        monkeypatch.setattr(session_live_state, "_executor", executor)
        try:
            yield SimpleNamespace(
                app=app, tasks=tasks, conversations=conversations, callbacks=callbacks
            )
        finally:
            session_live_state.configure(None)


def _running(env: Any, runner: str = "runner_old", host: str = _HOST) -> Any:
    """Declare real work carried by a runner-bound conversation."""
    conv = env.conversations.create_conversation(runner_id=runner, host_id=host, workspace="/work")
    task = env.tasks.create(
        goal="Complete child work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        conversation_id=conv.id,
    )
    env.tasks.transition(task.id, "ready")
    return env.tasks.transition(task.id, "running")


def _reply(env: Any, monkeypatch: pytest.MonkeyPatch, verdict: str | None) -> list[str]:
    """Answer the real status RPC, replacing only the external host transport."""
    queried: list[str] = []

    def send(conn: Any, data: str) -> None:
        frame = decode_host_frame(data)
        queried.append(frame.runner_id)
        if verdict is not None:
            conn.pending_runner_status[frame.request_id].set_result({"status": verdict})

    monkeypatch.setattr(env.app.state.host_registry, "send_text", send)
    monkeypatch.setattr(sessions, "_HOST_RUNNER_STATUS_TIMEOUT_S", 0.01)
    return queried


@pytest.mark.asyncio
async def test_runner_exit_closes_bound_running_tasks_with_durable_reason(
    recovery_app: Any,
) -> None:
    env = recovery_app
    task = _running(env)
    unaffected = _running(env, "runner_new")
    await env.callbacks["on_runner_exited"]("runner_old", "process exited with code 1")
    closed = env.tasks.get(task.id)
    assert closed.state == "failed"
    assert closed.closed_at is not None
    assert "runner_exited" in closed.terminal_reason
    assert "runner_old" in closed.terminal_reason
    assert closed.attempts == 1
    assert env.tasks.list_checks(task.id) == []
    assert env.tasks.get(unaffected.id).state == "running"
    await env.callbacks["on_runner_exited"]("runner_old", "duplicate report")
    assert env.tasks.get(task.id) == closed


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["dead", "unknown", "alive", None])
async def test_host_reconnect_reconciles_only_authoritatively_dead_runners(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str | None,
) -> None:
    env = recovery_app
    child = _running(env)
    sibling = _running(env)
    other_host = _running(env, "runner_elsewhere", _OTHER_HOST)
    queried = _reply(env, monkeypatch, verdict)
    await env.callbacks["on_host_connect"](_HOST, None)
    expected = "failed" if verdict in ("dead", "unknown") else "running"
    assert env.tasks.get(child.id).state == expected
    assert env.tasks.get(sibling.id).state == expected
    assert env.tasks.get(other_host.id).state == "running"
    assert queried == ["runner_old"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["dead", "unknown", "alive", None])
async def test_a_dropped_runner_is_asked_about_without_awaiting_a_host_reconnect(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str | None,
) -> None:
    """The grace expiring is the question; only the host's answer reconciles.

    Before this, an interrupted task read ``running`` until its host
    happened to reconnect — 2h43m on 2026-09-10, and only because the
    desktop was rebuilt.
    """
    env = recovery_app
    task = _running(env)
    other_host = _running(env, "runner_elsewhere", _OTHER_HOST)
    queried = _reply(env, monkeypatch, verdict)
    monkeypatch.setattr(sessions, "RUNNER_DISCONNECT_GRACE_S", 0)

    await env.callbacks["on_runner_disconnect"]("runner_old")
    await next(
        pending
        for pending in asyncio.all_tasks()
        if pending.get_name() == "runner-disconnect-grace-runner_old"
    )

    assert env.tasks.get(task.id).state == (
        "failed" if verdict in ("dead", "unknown") else "running"
    )
    assert env.tasks.get(other_host.id).state == "running"
    assert queried == ["runner_old"]


@pytest.mark.asyncio
async def test_transport_disconnect_does_not_close_durable_work(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = recovery_app
    task = _running(env)
    monkeypatch.setattr(sessions, "RUNNER_DISCONNECT_GRACE_S", 0)
    await env.callbacks["on_runner_disconnect"]("runner_old")
    grace_task = next(
        pending
        for pending in asyncio.all_tasks()
        if pending.get_name() == "runner-disconnect-grace-runner_old"
    )
    await grace_task
    assert env.tasks.get(task.id).state == "running"


@pytest.mark.asyncio
async def test_stale_exit_does_not_fail_tasks_rebound_to_another_runner(recovery_app: Any) -> None:
    env = recovery_app
    task = _running(env)
    env.conversations.clear_runner_id(task.conversation_id)
    env.conversations.set_runner_id(task.conversation_id, "runner_new")
    await env.callbacks["on_runner_exited"]("runner_old", "late exit report")
    assert env.tasks.get(task.id).state == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["runner", "host", "connection", "completed"])
async def test_stale_host_reply_cannot_close_recovered_work(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    env = recovery_app
    task = _running(env)

    def send(conn: Any, data: str) -> None:
        frame = decode_host_frame(data)
        if change == "runner":
            env.conversations.clear_runner_id(task.conversation_id)
            env.conversations.set_runner_id(task.conversation_id, "runner_new")
        elif change == "host":
            env.conversations.set_host_id(task.conversation_id, _OTHER_HOST)
        elif change == "connection":
            env.app.state.host_registry.register(_HOST, SimpleNamespace(), conn.hello, owner=None)
        else:
            env.tasks.record_check(task.id, outcome="passed", provenance="platform_observed")
            env.tasks.transition(task.id, "succeeded", terminal_reason="verified")
        conn.pending_runner_status[frame.request_id].set_result({"status": "dead"})

    monkeypatch.setattr(env.app.state.host_registry, "send_text", send)
    await env.callbacks["on_host_connect"](_HOST, None)
    assert env.tasks.get(task.id).state == ("succeeded" if change == "completed" else "running")


@pytest.mark.asyncio
async def test_exit_preserves_drafts_ready_and_terminal_tasks(recovery_app: Any) -> None:
    env = recovery_app
    running = _running(env)
    succeeded = _running(env)
    env.tasks.record_check(succeeded.id, outcome="passed", provenance="platform_observed")
    env.tasks.transition(succeeded.id, "succeeded", terminal_reason="verified")
    draft = env.tasks.create(
        goal="Pending work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        conversation_id=running.conversation_id,
    )
    ready = env.tasks.create(
        goal="Queued work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        conversation_id=running.conversation_id,
    )
    env.tasks.transition(ready.id, "ready")
    await env.callbacks["on_runner_exited"]("runner_old", "crashed")
    assert env.tasks.get(running.id).state == "failed"
    assert env.tasks.get(draft.id).state == "draft"
    assert env.tasks.get(ready.id).state == "ready"
    assert env.tasks.get(succeeded.id).state == "succeeded"


@pytest.mark.asyncio
async def test_host_reconnect_keeps_a_live_runner_without_querying_death(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = recovery_app
    task = _running(env)
    queried = _reply(env, monkeypatch, "dead")
    monkeypatch.setattr(env.app.state.tunnel_registry, "get", lambda _runner_id: object())
    await env.callbacks["on_host_connect"](_HOST, None)
    assert env.tasks.get(task.id).state == "running"
    assert queried == []


@pytest.mark.asyncio
async def test_host_recovery_bounds_concurrent_process_queries(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = recovery_app
    tasks = [_running(env, f"runner_{index}") for index in range(7)]
    pending = 0
    peak = 0

    def send(conn: Any, data: str) -> None:
        nonlocal pending, peak
        frame = decode_host_frame(data)
        pending += 1
        peak = max(peak, pending)

        def reply() -> None:
            nonlocal pending
            pending -= 1
            conn.pending_runner_status[frame.request_id].set_result({"status": "dead"})

        asyncio.get_running_loop().call_soon(reply)

    monkeypatch.setattr(env.app.state.host_registry, "send_text", send)
    await env.callbacks["on_host_connect"](_HOST, None)
    assert 1 < peak <= 4
    assert all(env.tasks.get(task.id).state == "failed" for task in tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_rebound", [False, True])
async def test_hostless_child_requires_a_matching_runner_host_binding(
    recovery_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    parent_rebound: bool,
) -> None:
    env = recovery_app
    parent = env.conversations.create_conversation(
        runner_id="runner_old",
        host_id=_HOST,
        workspace="/work",
    )
    parent_task = env.tasks.create(
        goal="Coordinate child work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        conversation_id=parent.id,
    )
    env.tasks.transition(parent_task.id, "ready")
    env.tasks.transition(parent_task.id, "running")
    child = env.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        runner_id="runner_old",
        title="child",
    )
    task = env.tasks.create(
        goal="Child work",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest -q"},
        conversation_id=child.id,
    )
    env.tasks.transition(task.id, "ready")
    env.tasks.transition(task.id, "running")
    if parent_rebound:
        env.conversations.clear_runner_id(parent.id)
        env.conversations.set_runner_id(parent.id, "runner_new")
    queried = _reply(env, monkeypatch, "unknown")
    await env.callbacks["on_host_connect"](_HOST, None)
    assert env.tasks.get(task.id).state == ("running" if parent_rebound else "failed")
    # The parent has its own active task; a rebound parent is queried on its
    # new runner, while the hostless child must not query its stale runner.
    assert queried == (["runner_new"] if parent_rebound else ["runner_old"])
