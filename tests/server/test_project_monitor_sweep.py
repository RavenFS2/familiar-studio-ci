"""The sweep drives every enabled monitor row and explains every pause."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from starlette.responses import JSONResponse

from omnigent.stores.project_monitor import (
    APPROVAL_REQUIRED,
    EMERGENCY_STOPPED,
    POLICY_DENIED,
    ProjectMonitorStore,
)
from tests.server.routes.test_project_governance import conversation, send, start_payload
from tests.server.routes.test_project_governance import harness as governance_harness
from tests.server.test_jarvis_runtime import runtime

harness = governance_harness
BROKER = "omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call"
STOP_GUARD = "omnigent.server.emergency_stop.require_tree_running"


def _monitored_runtime(tmp_path):
    adapter, _profile = runtime()
    # No Jarvis profile knows this project: the durable row is the only authority.
    adapter.store.get_for_session.return_value = None
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    monitors = ProjectMonitorStore(f"sqlite:///{tmp_path / 'sweep.db'}")
    monitors.upsert_enabled("root", "alice")
    return adapter, monitors


def _text_result(body: dict) -> JSONResponse:
    return JSONResponse({"result": {"content": [{"type": "text", "text": json.dumps(body)}]}})


async def test_sweep_refills_enabled_rows_without_any_profile(tmp_path):
    from omnigent.server.project_monitor_sweep import sweep_project_monitors

    adapter, monitors = _monitored_runtime(tmp_path)
    broker = AsyncMock(return_value=_text_result({"admitted": 1}))
    with patch(BROKER, broker), patch(STOP_GUARD):
        outcomes = await sweep_project_monitors(monitors, adapter, now=100.0)
    assert outcomes == {"root": "checked"}
    assert broker.await_count == 1
    assert broker.call_args.kwargs["actor"] == {"run_as": "alice"}
    row = monitors.get("root")
    assert row["last_outcome"] == "checked" and row["last_tick_at"] == 100.0
    assert row["paused_reason"] is None


async def test_approval_required_pauses_with_reason_until_explicit_resume(tmp_path):
    from omnigent.server.project_monitor_sweep import sweep_project_monitors

    adapter, monitors = _monitored_runtime(tmp_path)
    broker = AsyncMock(
        return_value=JSONResponse({"result": {"input_required": {"requestState": "approval"}}})
    )
    with (
        patch(BROKER, broker),
        patch(STOP_GUARD),
        patch("omnigent.stores.project_work_queue.ProjectWorkQueueStore") as queue,
    ):
        assert await sweep_project_monitors(monitors, adapter, now=1.0) == {
            "root": APPROVAL_REQUIRED
        }
        queue.return_value.pause.assert_called_once_with("root", True)
        assert monitors.get("root")["paused_reason"] == APPROVAL_REQUIRED
        # A paused row is skipped on every later tick: nothing synthesizes consent.
        assert await sweep_project_monitors(monitors, adapter, now=2.0) == {}
        assert broker.await_count == 1
        monitors.resume("root")
        broker.return_value = _text_result({"admitted": 0})
        assert await sweep_project_monitors(monitors, adapter, now=3.0) == {"root": "checked"}
    assert broker.await_count == 2


async def test_policy_denied_queue_result_pauses_with_its_own_reason(tmp_path):
    from omnigent.server.project_monitor_sweep import sweep_project_monitors

    adapter, monitors = _monitored_runtime(tmp_path)
    broker = AsyncMock(return_value=_text_result({"admitted": 0, "paused_reason": POLICY_DENIED}))
    with patch(BROKER, broker), patch(STOP_GUARD):
        assert await sweep_project_monitors(monitors, adapter) == {"root": POLICY_DENIED}
    assert monitors.get("root")["paused_reason"] == POLICY_DENIED


async def test_emergency_stop_marks_the_row_and_the_sweep_never_rearms_it(tmp_path):
    from omnigent.server.emergency_stop import EmergencyStopActiveError
    from omnigent.server.project_monitor_sweep import (
        mark_emergency_stopped,
        sweep_project_monitors,
    )

    adapter, monitors = _monitored_runtime(tmp_path)
    # Stores without a storage location (fakes, foreign stores) are a no-op.
    assert mark_emergency_stopped(SimpleNamespace(), "root") is None
    conversations = SimpleNamespace(storage_location=monitors.storage_location)
    assert mark_emergency_stopped(conversations, "unknown") is None
    assert mark_emergency_stopped(conversations, "root")["paused_reason"] == EMERGENCY_STOPPED
    broker = AsyncMock()
    with patch(BROKER, broker):
        assert await sweep_project_monitors(monitors, adapter) == {}
    broker.assert_not_called()
    # A stop observed by the refill itself (signal handler path) pauses the same way.
    monitors.resume("root")
    with patch(BROKER, broker), patch(STOP_GUARD, side_effect=EmergencyStopActiveError("x")):
        assert await sweep_project_monitors(monitors, adapter) == {"root": "stopped"}
    assert monitors.get("root")["paused_reason"] == EMERGENCY_STOPPED
    broker.assert_not_called()


async def test_one_failing_row_does_not_stop_the_others(tmp_path):
    from omnigent.server.project_monitor_sweep import sweep_project_monitors

    adapter, monitors = _monitored_runtime(tmp_path)
    monitors.upsert_enabled("other", "alice")
    # Rows sweep in a stable order, so the first one raising must not cost the
    # second its tick.
    broker = AsyncMock(side_effect=[RuntimeError("boom"), _text_result({"admitted": 1})])
    with patch(BROKER, broker), patch(STOP_GUARD):
        outcomes = await sweep_project_monitors(monitors, adapter)
    assert outcomes == {"other": "error", "root": "checked"}
    assert monitors.get("other")["last_outcome"] == "error"
    assert monitors.get("root")["last_outcome"] == "checked"
    # An error is not a pause: the row stays armed for the next tick.
    assert monitors.get("other")["paused_reason"] is None


def test_monitor_actions_are_root_only_and_resume_unpauses_the_queue(harness):
    from omnigent.stores.project_work_queue import ProjectWorkQueueStore
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
    from tests.orchestration.test_project_work_queue import node

    client, governance, conversations = harness
    root = uuid4().hex
    conversations[root] = conversation(root, labels={})
    child = uuid4().hex
    conversations[child] = conversation(
        child, parent_conversation_id=root, root_conversation_id=root, labels={}
    )
    assert send(client, root, "start", start_payload(), 0).status_code == 200
    state = governance.get_for_session(root)
    state.pop("delivery_protocol")
    state.update(phase="ready", revision=1)
    governance.save(state, expected_revision=0)
    tasks = SqlAlchemyTaskStore(governance.storage_location)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    queue = ProjectWorkQueueStore(governance.storage_location)
    queue.publish(root, [node("api", "backend")], expected_revision=1)
    monitors = ProjectMonitorStore(governance.storage_location)
    assert monitors.get(root)["enabled"] is True
    monitors.pause(root, APPROVAL_REQUIRED)
    queue.pause(root, True)

    assert send(client, child, "monitor_resume", {}, 0).status_code == 403
    read = send(client, root, "monitor_read", {}, 0)
    assert read.status_code == 200, read.text
    assert read.json()["monitor"]["paused_reason"] == APPROVAL_REQUIRED
    assert send(client, root, "monitor_resume", {"x": 1}, 0).status_code == 422

    conversations[root].labels["omnigent.emergency_stop"] = "stopped"
    assert send(client, root, "monitor_resume", {}, 0).status_code == 409
    assert monitors.get(root)["paused_reason"] == APPROVAL_REQUIRED
    conversations[root].labels.clear()

    resumed = send(client, root, "monitor_resume", {}, 0)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["monitor"]["paused_reason"] is None
    assert resumed.json()["queue"]["paused"] is False
    assert queue.read(root)["paused"] is False
