"""Session-local stop confirmation reads execution without starting work."""

import asyncio
import inspect

import httpx
import pytest

from omnigent.runner import create_runner_app
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager


@pytest.fixture
async def env(monkeypatch):
    from omnigent.runner import os_shell_lifecycle

    monkeypatch.setattr(os_shell_lifecycle, "shell_lifecycle", os_shell_lifecycle.ShellLifecycle())
    manager = HarnessProcessManager()

    def unexpected_request(request):
        raise AssertionError(f"Execution status must not contact the server: {request.method}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as server:
        app = create_runner_app(process_manager=manager, server_client=server)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            yield app, manager, client


async def status(client):
    return await client.get("/v1/sessions/target/execution-status")


def set_harness(app, harness):
    route = next(route for route in app.routes if route.name == "post_session_events")
    resolver = inspect.getclosurevars(route.endpoint).nonlocals["_session_harness_name"]
    inspect.getclosurevars(resolver).nonlocals["_session_harness_overrides"]["target"] = harness


@pytest.mark.asyncio
async def test_inactive_snapshot_does_not_launch_or_change_state(env, monkeypatch):
    app, manager, client = env

    def no_spawn(*args, **kwargs):
        raise AssertionError("Read must not acquire or launch a harness")

    monkeypatch.setattr(manager, "get_client", no_spawn)
    response = await status(client)
    assert response.status_code == 200
    assert response.json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    assert app.state.active_turns == {}
    assert app.state.native_pane_status == {}
    assert not manager.has_session("target")


@pytest.mark.asyncio
async def test_none_sentinel_and_unfinished_task_are_active_done_task_is_not(env):
    app, _, client = env
    set_harness(app, "claude-sdk")
    app.state.active_turns["target"] = None
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    app.state.active_turns["target"] = task
    try:
        assert (await status(client)).json() == {
            "active": True,
            "os_shells_drained": True,
            "os_admission_stopped": False,
        }
    finally:
        release.set()
        await task
    assert (await status(client)).json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    assert app.state.active_turns["target"] is task


@pytest.mark.asyncio
async def test_real_manager_inflight_is_session_scoped(env):
    app, manager, client = env
    app.state.active_turns["neighbor"] = None
    app.state.native_pane_status["neighbor"] = "running"
    manager.mark_in_flight("neighbor", "neighbor-response")
    assert (await status(client)).json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    manager.mark_in_flight("target", "target-response")
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    manager.clear_in_flight("target")
    assert (await status(client)).json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pane_status,active",
    [
        ("running", True),
        ("waiting", True),
        ("launching", True),
        ("idle", False),
        ("failed", False),
    ],
)
async def test_native_pane_execution_states(env, pane_status, active):
    app, _, client = env
    set_harness(app, "claude-native")
    app.state.native_pane_status["target"] = pane_status
    assert (await status(client)).json() == {
        "active": active,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["manager_error", "manager_shape", "pane", "turn"])
async def test_unknown_state_never_reports_inactive(env, monkeypatch, failure):
    app, manager, client = env
    if failure == "manager_error":

        def broken(_session_id):
            raise RuntimeError("private process details")

        monkeypatch.setattr(manager, "has_active_turn", broken)
    elif failure == "manager_shape":
        monkeypatch.setattr(manager, "has_active_turn", lambda _: None)
    elif failure == "pane":
        set_harness(app, "claude-native")
        app.state.native_pane_status["target"] = "unknown"
    else:
        app.state.active_turns["target"] = object()
    response = await status(client)
    assert response.status_code == 503
    assert response.json() == {"error": "execution_status_unavailable"}


@pytest.mark.asyncio
async def test_scaffold_has_no_authoritative_manager_and_auth_is_required():
    async with httpx.AsyncClient() as server:
        app = create_runner_app(server_client=server, auth_token="test-local-token")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            assert (await status(client)).status_code == 401
            response = await client.get(
                "/v1/sessions/target/execution-status",
                headers={"Authorization": "Bearer test-local-token"},
            )
            assert response.status_code == 503
            assert response.json() == {"error": "execution_status_unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_status", ["waiting", "running"])
async def test_yielded_sdk_cached_status_is_not_active_execution(env, cached_status):
    app, manager, client = env
    set_harness(app, "claude-sdk")
    app.state.native_pane_status["target"] = cached_status
    assert (await status(client)).json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    manager.mark_in_flight("target", "sdk-response")
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }
    manager.clear_in_flight("target")
    app.state.active_turns["target"] = None
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": True,
        "os_admission_stopped": False,
    }


@pytest.mark.asyncio
async def test_stopping_yielded_sdk_publishes_idle_only_for_target_without_spawn(env, monkeypatch):
    app, manager, client = env
    set_harness(app, "claude-sdk")
    app.state.native_pane_status.update(target="waiting", neighbor="running")

    def no_spawn(*args, **kwargs):
        raise AssertionError("No active turn: stop must not create a harness")

    monkeypatch.setattr(manager, "get_client", no_spawn)
    response = await client.post("/v1/sessions/target/events", json={"type": "stop_session"})
    assert response.status_code == 204
    assert app.state.native_pane_status["target"] == "idle"
    assert app.state.native_pane_status["neighbor"] == "running"
    event = app.state.session_event_queues["target"].get_nowait()
    assert event == {"type": "session.status", "status": "idle"}
    assert "neighbor" not in app.state.session_event_queues


@pytest.mark.asyncio
async def test_stop_does_not_publish_idle_over_sdk_inflight(env):
    app, manager, client = env
    set_harness(app, "claude-sdk")
    app.state.native_pane_status["target"] = "waiting"
    manager.mark_in_flight("target", "sdk-response")
    response = await client.post("/v1/sessions/target/events", json={"type": "stop_session"})
    assert response.status_code == 204
    assert app.state.native_pane_status["target"] == "waiting"
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": True,
        "os_admission_stopped": True,
    }


@pytest.mark.asyncio
async def test_delayed_stop_does_not_clear_newer_yielded_turn_status(env, monkeypatch):
    app, _, client = env
    set_harness(app, "claude-sdk")
    route = next(route for route in app.routes if route.name == "post_session_events")
    bindings = inspect.getclosurevars(route.endpoint).nonlocals
    app.state.native_pane_status["target"] = "waiting"

    async def new_turn_during_stop(_harness, session_id):
        bindings["_turn_bind_epoch"][session_id] = 2
        app.state.native_pane_status[session_id] = "waiting"

    monkeypatch.setattr(bindings["_native_interrupt_runner"], "stop", new_turn_during_stop)
    response = await client.post("/v1/sessions/target/events", json={"type": "stop_session"})
    assert response.status_code == 204
    assert app.state.native_pane_status["target"] == "waiting"
    queue = app.state.session_event_queues.get("target")
    while queue is not None and not queue.empty():
        event = queue.get_nowait()
        assert event.get("type") != "session.status" or event.get("status") != "idle"


@pytest.mark.asyncio
async def test_detached_tool_dispatch_is_active_until_stop_cleanup(env, monkeypatch):
    from omnigent.inner import os_env
    from omnigent.runner.os_shell_lifecycle import shell_lifecycle
    from omnigent.runner.tool_dispatch import _execute_os_env_tool

    app, _, client = env
    set_harness(app, "claude-sdk")
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Environment:
        async def shell(self, **_kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
                raise

        def close(self):
            assert release.is_set()

    monkeypatch.setattr(os_env, "create_os_environment", lambda _: Environment())
    route = next(route for route in app.routes if route.name == "post_session_events")
    bindings = inspect.getclosurevars(route.endpoint).nonlocals

    async def teardown_waits_for_tool(_harness, session_id):
        # SDK teardown can itself wait for MCP cancellation. Shell cleanup must
        # already be running, and no replacement turn may bind in this await.
        await asyncio.wait_for(cleaning.wait(), timeout=1)
        with pytest.raises(RuntimeError, match="stop is still"):
            shell_lifecycle.resume(session_id)
        await release.wait()

    monkeypatch.setattr(bindings["_native_interrupt_runner"], "stop", teardown_waits_for_tool)
    task = asyncio.create_task(
        _execute_os_env_tool(
            "sys_os_shell",
            {"command": "test"},
            conversation_id="target",
        )
    )
    await started.wait()
    assert not app.state.active_turns  # SDK ended; MCP handler is independent.
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": False,
        "os_admission_stopped": False,
    }
    stop = asyncio.create_task(
        client.post("/v1/sessions/target/events", json={"type": "stop_session"})
    )
    await cleaning.wait()
    assert not stop.done()
    assert (await status(client)).json()["os_shells_drained"] is False
    release.set()
    assert (await stop).status_code == 204
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await status(client)).json() == {
        "active": False,
        "os_shells_drained": True,
        "os_admission_stopped": True,
    }


@pytest.mark.asyncio
async def test_managed_process_uncertainty_prevents_complete_execution_proof(env):
    from omnigent.runner.os_shell_lifecycle import shell_lifecycle

    _, _, client = env
    shell_lifecycle.note_managed_start("target")
    assert (await status(client)).json() == {
        "active": True,
        "os_shells_drained": False,
        "os_admission_stopped": False,
    }


@pytest.mark.asyncio
async def test_empty_registry_is_not_stop_fence_proof(env):
    from omnigent.runner.os_shell_lifecycle import shell_lifecycle

    app, _, client = env
    set_harness(app, "claude-sdk")
    assert (await status(client)).json()["os_admission_stopped"] is False
    response = await client.post("/v1/sessions/target/events", json={"type": "stop_session"})
    assert response.status_code == 204
    assert (await status(client)).json()["os_admission_stopped"] is True
    shell_lifecycle.resume("target")
    assert (await status(client)).json()["os_admission_stopped"] is False
