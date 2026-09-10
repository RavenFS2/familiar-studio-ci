"""Schema and invocation contracts for Windows managed-process tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.os_env import build_os_env_tools


class _FakeEnvironment:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def process_start(self, command: str) -> dict[str, object]:
        self.calls.append(("start", {"command": command}))
        return {"handle_id": "process_1", "state": "running"}

    async def process_status(self, handle_id: str) -> dict[str, object]:
        self.calls.append(("status", {"handle_id": handle_id}))
        return {"handle_id": handle_id, "state": "running"}

    async def process_logs(
        self, handle_id: str, max_chars: int | None = None
    ) -> dict[str, object]:
        self.calls.append(("logs", {"handle_id": handle_id, "max_chars": max_chars}))
        return {"handle_id": handle_id, "output": "ready"}

    async def process_stop(self, handle_id: str) -> dict[str, object]:
        self.calls.append(("stop", {"handle_id": handle_id}))
        return {"handle_id": handle_id, "state": "stopped"}


_CTX = ToolContext(task_id="task", agent_id="agent", workspace=Path("."))


def test_builder_advertises_process_tools_only_when_enabled() -> None:
    env = _FakeEnvironment()
    disabled = {tool.name() for tool in build_os_env_tools(env, include_managed_processes=False)}  # type: ignore[arg-type]
    enabled = {tool.name() for tool in build_os_env_tools(env, include_managed_processes=True)}  # type: ignore[arg-type]

    expected = {
        "sys_os_process_start",
        "sys_os_process_status",
        "sys_os_process_logs",
        "sys_os_process_stop",
    }
    assert not (disabled & expected)
    assert expected <= enabled


@pytest.mark.parametrize(
    ("name", "arguments", "expected_call"),
    [
        ("sys_os_process_start", {"command": "serve.bat"}, ("start", {"command": "serve.bat"})),
        (
            "sys_os_process_status",
            {"handle_id": "process_1"},
            ("status", {"handle_id": "process_1"}),
        ),
        (
            "sys_os_process_logs",
            {"handle_id": "process_1", "max_chars": 500},
            ("logs", {"handle_id": "process_1", "max_chars": 500}),
        ),
        (
            "sys_os_process_stop",
            {"handle_id": "process_1"},
            ("stop", {"handle_id": "process_1"}),
        ),
    ],
)
def test_process_tools_forward_to_shared_environment(
    name: str,
    arguments: dict[str, object],
    expected_call: tuple[str, dict[str, object]],
) -> None:
    env = _FakeEnvironment()
    tools = {tool.name(): tool for tool in build_os_env_tools(env, include_managed_processes=True)}  # type: ignore[arg-type]

    result = json.loads(tools[name].invoke(json.dumps(arguments), _CTX))

    assert "error" not in result
    assert env.calls == [expected_call]


def test_process_schemas_require_command_or_handle() -> None:
    env = _FakeEnvironment()
    tools = {tool.name(): tool for tool in build_os_env_tools(env, include_managed_processes=True)}  # type: ignore[arg-type]
    start = tools["sys_os_process_start"].get_schema()["function"]["parameters"]
    assert start["required"] == ["command"]
    for name in (
        "sys_os_process_status",
        "sys_os_process_logs",
        "sys_os_process_stop",
    ):
        schema: dict[str, Any] = tools[name].get_schema()["function"]["parameters"]
        assert schema["required"] == ["handle_id"]
        assert schema["additionalProperties"] is False
