"""Runner wiring for session-scoped managed processes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.tool_dispatch import (
    NATIVE_RELAY_TOOL_NAMES,
    _execute_os_env_tool,
    build_native_relay_tool_schemas,
    execute_tool,
)
from omnigent.spec.types import AgentSpec


class _FakeEnvironment:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.closed = False

    async def process_start(self, command: str) -> dict[str, object]:
        self.calls.append(("start", command))
        return {"handle_id": "process_abc", "state": "running"}

    async def process_status(self, handle_id: str) -> dict[str, object]:
        self.calls.append(("status", handle_id))
        return {"handle_id": handle_id, "state": "running"}

    async def process_logs(
        self, handle_id: str, max_chars: int | None = None
    ) -> dict[str, object]:
        self.calls.append(("logs", (handle_id, max_chars)))
        return {"handle_id": handle_id, "output": "ready"}

    async def process_stop(self, handle_id: str) -> dict[str, object]:
        self.calls.append(("stop", handle_id))
        return {"handle_id": handle_id, "state": "stopped"}

    def close(self) -> None:
        self.closed = True


class _FakeResourceRegistry:
    def __init__(self, env: _FakeEnvironment) -> None:
        self.env = env
        self.calls: list[tuple[str, str, object]] = []

    def resolve_environment(self, session_id: str, environment_id: str, agent_spec: object) -> Any:
        self.calls.append((session_id, environment_id, agent_spec))
        return self.env


def _pid_is_running(pid: int) -> bool:
    completed = subprocess.run(
        ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        check=False,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return f'"{pid}"' in completed.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        ("sys_os_process_start", {"command": "serve.bat"}, ("start", "serve.bat")),
        ("sys_os_process_status", {"handle_id": "process_abc"}, ("status", "process_abc")),
        (
            "sys_os_process_logs",
            {"handle_id": "process_abc", "max_chars": 321},
            ("logs", ("process_abc", 321)),
        ),
        ("sys_os_process_stop", {"handle_id": "process_abc"}, ("stop", "process_abc")),
    ],
)
async def test_process_dispatch_reuses_session_environment(
    name: str,
    args: dict[str, object],
    expected: tuple[str, object],
) -> None:
    env = _FakeEnvironment()
    resources = _FakeResourceRegistry(env)
    spec = object()

    raw = await _execute_os_env_tool(
        name,
        args,
        agent_spec=spec,  # type: ignore[arg-type]
        conversation_id="conv_1",
        resource_registry=resources,  # type: ignore[arg-type]
    )

    assert "error" not in json.loads(raw)
    assert env.calls == [expected]
    assert resources.calls == [("conv_1", "default", spec)]
    assert env.closed is False


@pytest.mark.asyncio
async def test_process_dispatch_fails_closed_without_session_registry() -> None:
    raw = await _execute_os_env_tool(
        "sys_os_process_start",
        {"command": "serve.bat"},
        conversation_id="conv_1",
        resource_registry=None,
    )
    assert json.loads(raw) == {
        "error": "managed_process_registry_unavailable",
        "message": "sys_os_process_start requires a session-scoped environment",
    }


@pytest.mark.asyncio
async def test_execute_tool_forwards_session_registry() -> None:
    env = _FakeEnvironment()
    resources = _FakeResourceRegistry(env)
    spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none")),
    )

    raw = await execute_tool(
        tool_name="sys_os_process_start",
        arguments=json.dumps({"command": "serve.bat"}),
        agent_spec=spec,
        conversation_id="conv_outer",
        resource_registry=resources,  # type: ignore[arg-type]
    )

    assert json.loads(raw)["state"] == "running"
    assert resources.calls == [("conv_outer", "default", spec)]
    assert env.closed is False


@pytest.mark.windows_only
def test_native_relay_advertises_managed_process_contracts_on_windows() -> None:
    expected = {
        "sys_os_process_start",
        "sys_os_process_status",
        "sys_os_process_logs",
        "sys_os_process_stop",
    }
    schema_names = {
        str(schema["name"])
        for schema in build_native_relay_tool_schemas(
            AgentSpec(
                spec_version=1,
                os_env=OSEnvSpec(
                    type="caller_process",
                    sandbox=OSEnvSandboxSpec(type="none"),
                ),
            )
        )
    }

    assert expected <= schema_names
    assert expected <= NATIVE_RELAY_TOOL_NAMES


@pytest.mark.windows_only
def test_native_relay_hides_managed_processes_without_os_environment() -> None:
    schema_names = {
        str(schema["name"])
        for schema in build_native_relay_tool_schemas(AgentSpec(spec_version=1))
    }

    assert not (
        schema_names
        & NATIVE_RELAY_TOOL_NAMES
        & {
            "sys_os_process_start",
            "sys_os_process_status",
            "sys_os_process_logs",
            "sys_os_process_stop",
        }
    )


@pytest.mark.windows_only
@pytest.mark.asyncio
async def test_session_cleanup_reaps_real_managed_process(
    tmp_path: Path,
) -> None:
    session_id = "conv_managed_cleanup"
    spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="windows_jobobject"),
        ),
    )
    resources = SessionResourceRegistry(runner_workspace=tmp_path)
    environment = resources.resolve_environment(session_id, "default", spec)
    assert isinstance(environment, CallerProcessOSEnvironment)
    shell_name = Path(environment.shell_path).name.lower()
    command = "ping -n 61 127.0.0.1 >NUL" if shell_name in ("cmd.exe", "cmd") else "sleep 60"

    pid = 0
    try:
        raw = await execute_tool(
            tool_name="sys_os_process_start",
            arguments=json.dumps({"command": command}),
            agent_spec=spec,
            conversation_id=session_id,
            resource_registry=resources,
        )
        pid = int(json.loads(raw)["pid"])
        assert _pid_is_running(pid)
    finally:
        await resources.cleanup_session(session_id)

    assert pid
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _pid_is_running(pid):
        await asyncio.sleep(0.05)
    assert not _pid_is_running(pid)
