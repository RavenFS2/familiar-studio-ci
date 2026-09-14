"""A turn may yield to real delegated work without closing its durable task."""

import asyncio
import json

import pytest

from omnigent.inner.executor import Executor, TurnComplete
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.schemas import CreateResponseRequest


class Context(TurnContext):
    def __init__(self, status="running", source="registry", stale=False, work_id="work-1"):
        super().__init__("response", asyncio.Queue(), asyncio.Event())
        self.status, self.source, self.stale = status, source, stale
        self.work_id = work_id
        self.calls = []

    async def dispatch_tool(self, call_id, name, arguments, agent):
        self.calls.append((name, json.loads(arguments)))
        if name == "task_declare":
            return json.dumps({"id": "parent-task", "state": "running"})
        if name in {"sys_session_send", "project_delegate"}:
            return json.dumps(
                {
                    "kind": "sub_agent",
                    "task_id": "child",
                    "work_id": self.work_id,
                    "status": "launching",
                }
            )
        if name == "sys_task_result":
            return json.dumps(
                {
                    "task_id": "child",
                    "work_id": "work-1",
                    "source": self.source,
                    "status": self.status,
                    "stale": self.stale,
                    "terminal": self.status in {"completed", "failed", "cancelled"},
                }
            )
        if name == "task_check":
            return json.dumps({"id": "check", "outcome": "passed"})
        if name == "task_close":
            return json.dumps({"id": "parent-task", "state": "succeeded"})
        if name == "sys_os_shell":
            return json.dumps({"exit_code": 0, "stdout": "1 passed", "stderr": ""})
        return json.dumps({"path": "project/plan.md"})


class Coordinator(Executor):
    def __init__(self, delegate_tool="sys_session_send"):
        self._tool_executor = None
        self.rounds = 0
        self.delegate_tool = delegate_tool

    async def run_turn(self, messages, tools, system_prompt, config=None):
        self.rounds += 1
        if self.rounds == 1:
            await self._tool_executor("task_declare", {"goal": "project"})
            await self._tool_executor("sys_os_write", {"path": "project/plan.md"})
            await self._tool_executor(self.delegate_tool, {"agent": "worker", "title": "build"})
        elif self.rounds == 2:
            yield TurnComplete(response="Worker returned; now verify the result.")
            return
        else:
            await self._tool_executor("task_check", {"task_id": "parent-task"})
            await self._tool_executor("task_close", {"task_id": "parent-task"})
        yield TurnComplete(response="Waiting for the worker.")


def request():
    names = [
        "task_declare",
        "task_check",
        "task_close",
        "task_list",
        "artifact_manifest",
        "sys_session_send",
        "project_delegate",
        "sys_task_result",
    ]
    return CreateResponseRequest(
        model="coordinator",
        input="build",
        tools=[
            {
                "type": "function",
                "name": name,
                "description": name,
                "parameters": {"type": "object"},
            }
            for name in names
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate_tool", ["sys_session_send", "project_delegate"])
async def test_parent_yields_then_verifies_after_child_finishes(monkeypatch, delegate_tool):
    monkeypatch.delenv("OMNIGENT_SOLO_VERIFICATION_COMMAND", raising=False)
    executor = Coordinator(delegate_tool)
    adapter = ExecutorAdapter(lambda: executor)
    first = Context()
    await adapter.run_turn(request(), first)
    assert executor.rounds == 1
    assert adapter._autonomous_lifecycle.active_task_id == "parent-task"
    assert adapter._autonomous_lifecycle.requires_completion
    assert not any(name in {"task_check", "task_close"} for name, _ in first.calls)
    second = Context(status="completed")
    await adapter.run_turn(request(), second)
    assert any(name == "task_close" for name, _ in second.calls)
    assert not adapter._autonomous_lifecycle.requires_completion


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate_tool", ["sys_session_send", "project_delegate"])
async def test_yield_preserves_verification_until_actual_dependency_finishes(
    monkeypatch, delegate_tool
):
    monkeypatch.setenv("OMNIGENT_SOLO_VERIFICATION_COMMAND", "project-check")
    executor = Coordinator(delegate_tool)
    adapter = ExecutorAdapter(lambda: executor)
    first = Context()
    await adapter.run_turn(request(), first)
    assert executor.rounds == 1
    assert not any(name == "sys_os_shell" for name, _ in first.calls)
    assert adapter._solo_verification.requires_verification
    second = Context(status="completed")
    await adapter.run_turn(request(), second)
    names = [name for name, _ in second.calls]
    assert names.index("sys_os_shell") < names.index("task_check") < names.index("task_close")
    assert not adapter._autonomous_lifecycle.requires_completion


@pytest.mark.asyncio
async def test_missing_result_tool_cannot_enable_waiting():
    executor = Coordinator()
    adapter = ExecutorAdapter(lambda: executor)
    turn = request()
    turn.tools = [tool for tool in turn.tools if tool["name"] != "sys_task_result"]
    context = Context()
    await adapter.run_turn(turn, context)
    assert not any(name == "sys_task_result" for name, _ in context.calls)
    assert any(name == "task_close" for name, _ in context.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delegate_tool,denied", [("project_delegate", True), ("unrelated_tool", False)]
)
async def test_only_accepted_framework_dispatch_receipts_allow_yield(delegate_tool, denied):
    class DispatchContext(Context):
        async def dispatch_tool(self, call_id, name, arguments, agent):
            if name == delegate_tool:
                result = json.loads(
                    await super().dispatch_tool(
                        call_id,
                        "project_delegate",
                        arguments,
                        agent,
                    )
                )
                if denied:
                    result["error"] = "launch_rejected"
                return json.dumps(result)
            return await super().dispatch_tool(call_id, name, arguments, agent)

    executor = Coordinator(delegate_tool)
    adapter = ExecutorAdapter(lambda: executor)
    context = DispatchContext()
    await adapter.run_turn(request(), context)
    assert not any(name == "sys_task_result" for name, _ in context.calls)
    assert any(name == "task_close" for name, _ in context.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate_tool", ["sys_session_send", "project_delegate"])
@pytest.mark.parametrize(
    "status,source,stale,work_id",
    [
        ("completed", "registry", False, "work-1"),
        ("failed", "registry", False, "work-1"),
        ("running", "transcript", False, "work-1"),
        ("running", "registry", True, "work-1"),
        ("running", "registry", False, "replacement-work"),
    ],
)
async def test_unverified_or_terminal_child_does_not_bypass_completion(
    status, source, stale, work_id, delegate_tool
):
    executor = Coordinator(delegate_tool)
    adapter = ExecutorAdapter(lambda: executor)
    context = Context(status, source, stale, work_id)
    await adapter.run_turn(request(), context)
    assert any(name == "task_close" for name, _ in context.calls)
    assert not adapter._autonomous_lifecycle.requires_completion


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry_state", ["running", "failed", "foreign", "superseded", "absent"]
)
async def test_project_wait_is_confirmed_by_real_runner_registry(monkeypatch, registry_state):
    from omnigent.runner import app as runner_app
    from omnigent.runner.tool_dispatch import _subagent_task_result

    monkeypatch.delenv("OMNIGENT_SOLO_VERIFICATION_COMMAND", raising=False)
    monkeypatch.setattr(runner_app, "_subagent_work_by_child", {})
    monkeypatch.setattr(runner_app, "_subagent_work_by_parent", {})
    monkeypatch.setattr(runner_app, "_drained_delivered_subagent_children", set())
    entry = runner_app.register_subagent_work(
        parent_session_id="foreign" if registry_state == "foreign" else "parent",
        child_session_id="child",
        agent="product",
        title="council proposal",
    )
    accepted_work_id = entry.work_id
    if registry_state == "failed":
        entry.status = "failed"
    elif registry_state == "superseded":
        runner_app.register_subagent_work(
            parent_session_id="parent", child_session_id="child", agent="product", title="new work"
        )
    elif registry_state == "absent":
        runner_app._subagent_work_by_child.clear()

    class RegistryContext(Context):
        async def dispatch_tool(self, call_id, name, arguments, agent):
            if name == "sys_task_result":
                self.calls.append((name, json.loads(arguments)))
                return await _subagent_task_result(
                    json.loads(arguments),
                    conversation_id="parent",
                    server_client=None,
                )
            return await super().dispatch_tool(call_id, name, arguments, agent)

    executor = Coordinator("project_delegate")
    adapter = ExecutorAdapter(lambda: executor)
    context = RegistryContext(work_id=accepted_work_id)
    await adapter.run_turn(request(), context)
    if registry_state == "running":
        assert executor.rounds == 1
        assert adapter._autonomous_lifecycle.active_task_id == "parent-task"
        assert adapter._autonomous_lifecycle.requires_completion
        assert not any(name in {"task_check", "task_close"} for name, _ in context.calls)
        entry.status = "completed"
        later = RegistryContext(work_id=accepted_work_id)
        await adapter.run_turn(request(), later)
        assert any(name == "task_close" for name, _ in later.calls)
        assert not adapter._autonomous_lifecycle.requires_completion
    else:
        assert any(name == "task_close" for name, _ in context.calls)
        assert not adapter._autonomous_lifecycle.requires_completion
