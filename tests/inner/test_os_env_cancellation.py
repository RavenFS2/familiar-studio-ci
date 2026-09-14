"""Real, test-owned shell trees must not outlive cancellation or parent EOF."""

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment
from omnigent.inner.sandbox import SandboxPolicy


def environment(path: Path) -> CallerProcessOSEnvironment:
    return CallerProcessOSEnvironment(
        spec=OSEnvSpec(type="caller_process"),
        cwd=path,
        shell_path=sys.executable,
        sandbox=SandboxPolicy(
            backend_type="none",
            active=False,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        ),
    )


def command() -> str:
    child = (
        "from pathlib import Path; import time; "
        "Path('ready').touch(); time.sleep(2); Path('late').touch()"
    )
    return f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]).wait()"


async def ready(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not (path / "ready").exists():
        assert time.monotonic() < deadline, "test-owned child did not start"
        await asyncio.sleep(0.02)


def test_async_cancel_waits_for_shell_tree_and_next_request_is_usable(tmp_path: Path) -> None:
    async def run() -> None:
        env = environment(tmp_path)
        try:
            task = asyncio.create_task(env.shell(command(), timeout=20))
            await ready(tmp_path)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            result = await env.shell("print('next request')")
            assert result["stdout"].strip() == "next request"
            await asyncio.sleep(2.2)
            assert not (tmp_path / "late").exists()
        finally:
            env.close()

    asyncio.run(run())


def test_parent_pipe_eof_cancels_active_shell_tree(tmp_path: Path) -> None:
    async def run() -> None:
        env = environment(tmp_path)
        try:
            task = asyncio.create_task(env.shell(command(), timeout=20))
            await ready(tmp_path)
            proc = env._helper._proc
            assert proc is not None and proc.stdin is not None
            proc.stdin.close()  # Same control-channel EOF as a dead runner.
            await asyncio.wait_for(task, timeout=10)
            await asyncio.sleep(2.2)
            assert not (tmp_path / "late").exists()
        finally:
            env.close()

    asyncio.run(run())


def test_lost_cancel_pipe_still_waits_for_worker_and_reports_unknown(tmp_path, monkeypatch):
    async def run():
        env = environment(tmp_path)
        started, release = threading.Event(), threading.Event()

        def request(_payload):
            started.set()
            release.wait(5)
            return {"cancelled": True}

        def broken_cancel(_request_id):
            raise BrokenPipeError("owner pipe lost")

        monkeypatch.setattr(env._helper, "request", request)
        monkeypatch.setattr(env._helper, "cancel_request", broken_cancel)
        task = asyncio.create_task(env.shell("unused"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.03)
        assert not task.done()
        task.cancel()  # A second stop cannot bypass cleanup either.
        release.set()
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await task
        env.close()

    asyncio.run(run())


def test_kill_failure_never_returns_cancelled_tree_proof(tmp_path, monkeypatch):
    from omnigent.inner import os_env

    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(os_env.subprocess, "Popen", lambda *args, **kwargs: object())

    def failed_kill(_process):
        raise OSError("process group still alive")

    monkeypatch.setattr(os_env, "_kill_process_tree", failed_kill)
    result = os_env._shell_impl(
        command="unused",
        timeout=10,
        shell_path=sys.executable,
        cwd=tmp_path,
        cancel_event=cancel,
    )
    assert result["cleanup_failed"] is True
    assert "killed_process_tree" not in result
