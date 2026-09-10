"""Real-file and real-subprocess proof for the solo verification lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorEvent,
    Message,
    ToolSpec,
    TurnComplete,
)
from omnigent.runtime.harnesses._scaffold import TurnContext

_BROKEN_SOURCE = "VALUE =\n"
_FIXED_SOURCE = "VALUE = 1\n"


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode())


def _event_names(frames: list[bytes]) -> list[str]:
    return [
        line.removeprefix("event: ")
        for frame in frames
        for line in frame.decode().splitlines()
        if line.startswith("event: ")
    ]


class _RealFixtureContext(TurnContext):
    """Dispatch writes to disk and verification through a real subprocess."""

    def __init__(
        self,
        workspace: Path,
        command_argv: list[str],
        *,
        omit_exit_code: bool = False,
        pause_verification: bool = False,
    ) -> None:
        super().__init__(
            response_id="resp_k7_real_fixture",
            event_queue=asyncio.Queue(),
            cancelled=asyncio.Event(),
        )
        self.workspace = workspace
        self.command_argv = command_argv
        self.command = subprocess.list2cmdline(command_argv)
        self.omit_exit_code = omit_exit_code
        self.pause_verification = pause_verification
        self.verification_started = asyncio.Event()
        self.release_verification = asyncio.Event()
        self.calls: list[dict[str, Any]] = []
        self.mutations: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []

    def _fixture_path(self, raw_path: str) -> Path:
        path = (self.workspace / raw_path).resolve()
        path.relative_to(self.workspace.resolve())
        return path

    async def dispatch_tool(self, call_id: str, name: str, arguments: str, agent: str) -> str:
        del call_id, agent
        args = json.loads(arguments)
        self.calls.append({"name": name, "arguments": args})
        if name in {"sys_os_write", "sys_os_edit"}:
            path = self._fixture_path(args["path"])
            if name == "sys_os_write":
                content = args["content"]
            else:
                content = path.read_text(encoding="utf-8")
                old_text = args["oldText"]
                assert old_text in content
                content = content.replace(old_text, args["newText"], 1)
            path.write_bytes(content.encode())
            self.mutations.append(
                {
                    "generation": len(self.mutations) + 1,
                    "sha256": _sha256_bytes(path.read_bytes()),
                }
            )
            return json.dumps({"success": True, "path": str(path)})
        if name != "sys_os_shell":
            raise AssertionError(f"unexpected tool: {name}")

        assert args == {"command": self.command}
        process = await asyncio.create_subprocess_exec(
            *self.command_argv,
            cwd=self.workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.verification_started.set()
        if self.pause_verification:
            await self.release_verification.wait()
        stdout_bytes, stderr_bytes = await process.communicate()
        stdout = stdout_bytes.decode(errors="replace")
        stderr = stderr_bytes.decode(errors="replace")
        record = {
            "command": self.command,
            "cwd": str(self.workspace),
            "exit_code": process.returncode,
            "stdout_sha256": _sha256_text(stdout),
            "stderr_sha256": _sha256_text(stderr),
        }
        self.verifications.append(record)
        result: dict[str, Any] = {"stdout": stdout, "stderr": stderr}
        if not self.omit_exit_code:
            result["exit_code"] = process.returncode
        return json.dumps(result)


class _BrokenThenRepairExecutor(Executor):
    """Break the fixture once, then repair it from framework evidence."""

    def __init__(self, fixture_name: str) -> None:
        self.fixture_name = fixture_name
        self.round_messages: list[list[Message]] = []
        self._tool_executor = None

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        del tools, system_prompt, config
        self.round_messages.append(messages)
        assert self._tool_executor is not None
        if len(self.round_messages) == 1:
            await self._tool_executor(
                "sys_os_write",
                {"path": self.fixture_name, "content": _BROKEN_SOURCE},
            )
        else:
            repair_message = messages[-1]
            assert repair_message["metadata"]["solo_verification_repair"] is True
            assert "SyntaxError" in repair_message["content"]
            await self._tool_executor(
                "sys_os_edit",
                {
                    "path": self.fixture_name,
                    "oldText": _BROKEN_SOURCE,
                    "newText": _FIXED_SOURCE,
                },
            )
        yield TurnComplete(response=f"round {len(self.round_messages)} complete")


class _MutateEveryRoundExecutor(Executor):
    """Create a fresh mutation generation for every requested repair round."""

    def __init__(self, fixture_name: str) -> None:
        self.fixture_name = fixture_name
        self.rounds = 0
        self._tool_executor = None

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        del messages, tools, system_prompt, config
        self.rounds += 1
        assert self._tool_executor is not None
        await self._tool_executor(
            "sys_os_write",
            {"path": self.fixture_name, "content": f"ROUND = {self.rounds}\n"},
        )
        yield TurnComplete(response=f"round {self.rounds} complete")


async def _run_stream(
    monkeypatch: pytest.MonkeyPatch,
    executor: Executor,
    ctx: _RealFixtureContext,
) -> list[str]:
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest

    monkeypatch.setenv("OMNIGENT_SOLO_VERIFICATION_COMMAND", ctx.command)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="conv_k7_real")
    frames = [
        chunk
        async for chunk in adapter._stream_turn(  # type: ignore[arg-type]
            CreateResponseRequest(model="coding-agent", input="repair the fixture"),
            ctx,
            "coding-agent",
        )
    ]
    return _event_names(frames)


@pytest.mark.asyncio
async def test_k7_real_file_nonzero_repair_then_green_completes_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real broken file must fail a real gate before repair can complete."""
    fixture = tmp_path / "fixture.py"
    command_argv = [sys.executable, "-m", "py_compile", fixture.name]
    ctx = _RealFixtureContext(tmp_path, command_argv)
    executor = _BrokenThenRepairExecutor(fixture.name)

    events = await _run_stream(monkeypatch, executor, ctx)

    assert fixture.read_text(encoding="utf-8") == _FIXED_SOURCE
    assert ctx.mutations == [
        {"generation": 1, "sha256": _sha256_text(_BROKEN_SOURCE)},
        {"generation": 2, "sha256": _sha256_text(_FIXED_SOURCE)},
    ]
    assert [item["exit_code"] for item in ctx.verifications] == [1, 0]
    assert all(item["cwd"] == str(tmp_path) for item in ctx.verifications)
    assert events.count("response.completed") == 1
    assert "response.failed" not in events
    assert len(executor.round_messages) == 2
    trace = {
        "fixture_pre_sha256": ctx.mutations[0]["sha256"],
        "fixture_post_sha256": ctx.mutations[1]["sha256"],
        "command": ctx.command,
        "cwd": str(tmp_path),
        "ordered_mutation_generations": ctx.mutations,
        "verifications": ctx.verifications,
        "repair_count": 1,
        "terminal_event": events[-1],
    }
    print("FS_OMNI_03A_TRACE=" + json.dumps(trace, sort_keys=True))


@pytest.mark.asyncio
async def test_k7_cancellation_while_verification_pending_has_no_completed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cancellation during an in-flight real gate cannot produce Completed."""
    command_argv = [sys.executable, "-c", "import time; time.sleep(0.2)"]
    ctx = _RealFixtureContext(tmp_path, command_argv, pause_verification=True)
    executor = _MutateEveryRoundExecutor("cancel.py")
    stream_task = asyncio.create_task(_run_stream(monkeypatch, executor, ctx))

    await asyncio.wait_for(ctx.verification_started.wait(), timeout=5)
    ctx.cancelled.set()
    ctx.release_verification.set()
    events = await asyncio.wait_for(stream_task, timeout=5)

    assert "response.completed" not in events


@pytest.mark.asyncio
async def test_k7_missing_integer_exit_code_fails_without_completed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real command result without an integer exit code fails closed."""
    command_argv = [sys.executable, "-c", "print('gate ran')"]
    ctx = _RealFixtureContext(tmp_path, command_argv, omit_exit_code=True)
    executor = _MutateEveryRoundExecutor("missing-exit.py")

    events = await _run_stream(monkeypatch, executor, ctx)

    assert "response.completed" not in events
    assert events[-1] == "response.failed"
    assert len(ctx.verifications) == 3
