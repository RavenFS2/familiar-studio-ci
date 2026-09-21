"""Windows managed-process lifecycle for the session OS environment."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import omnigent.inner.os_env as os_env_module
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    CallerProcessOSEnvironment,
    _ManagedProcessRegistry,
    create_os_environment,
)

pytestmark = pytest.mark.windows_only


def _python_command(source: str) -> str:
    return subprocess.list2cmdline([sys.executable, "-c", source])


def _wait_for_state(
    registry: _ManagedProcessRegistry,
    handle_id: str,
    state: str,
    *,
    timeout: float = 5.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = registry.status(handle_id)
        if result.get("state") == state:
            return result
        time.sleep(0.05)
    return registry.status(handle_id)


def _pid_is_running(pid: int) -> bool:
    completed = subprocess.run(
        ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        check=False,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return f'"{pid}"' in completed.stdout


def test_start_returns_promptly_and_logs_remain_readable(tmp_path: Path) -> None:
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    started_at = time.monotonic()
    started = registry.start(
        _python_command("import time; print('ready', flush=True); time.sleep(60)")
    )
    try:
        assert time.monotonic() - started_at < 2.0
        assert started["state"] == "running"
        handle_id = str(started["handle_id"])
        deadline = time.monotonic() + 5
        logs: dict[str, object] = {}
        while time.monotonic() < deadline:
            logs = registry.logs(handle_id, max_chars=1000)
            if "ready" in str(logs.get("output", "")):
                break
            time.sleep(0.05)
        assert "ready" in str(logs["output"])
        assert registry.status(handle_id)["state"] == "running"
    finally:
        registry.close()


def test_natural_exit_preserves_code_and_bounded_logs(tmp_path: Path) -> None:
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    try:
        started = registry.start(_python_command("print('X' * 5000); raise SystemExit(7)"))
        handle_id = str(started["handle_id"])
        status = _wait_for_state(registry, handle_id, "exited")
        assert status["exit_code"] == 7
        logs = registry.logs(handle_id, max_chars=128)
        assert logs["truncated"] is True
        assert len(str(logs["output"])) <= 128
        assert logs["state"] == "exited"
    finally:
        registry.close()


def test_unknown_handle_fails_without_touching_processes(tmp_path: Path) -> None:
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    try:
        assert registry.status("process_missing") == {
            "error": "unknown_process_handle",
            "handle_id": "process_missing",
        }
        assert registry.logs("process_missing") == {
            "error": "unknown_process_handle",
            "handle_id": "process_missing",
        }
        assert registry.stop("process_missing") == {
            "error": "unknown_process_handle",
            "handle_id": "process_missing",
        }
    finally:
        registry.close()


def test_stop_reaps_owned_process_tree_only(tmp_path: Path) -> None:
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    child_pid_path = tmp_path / "child.pid"
    child_source = "import time; time.sleep(60)"
    parent_source = (
        "import pathlib, subprocess, sys, time; "
        f"p=subprocess.Popen([sys.executable, '-c', {child_source!r}]); "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(p.pid)); "
        "time.sleep(60)"
    )
    started = registry.start(_python_command(parent_source))
    handle_id = str(started["handle_id"])
    child_pid = 0
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_pid_path.exists():
            time.sleep(0.05)
        child_pid = int(child_pid_path.read_text())
        assert _pid_is_running(child_pid)

        stopped = registry.stop(handle_id)
        assert stopped["state"] == "stopped"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _pid_is_running(child_pid):
            time.sleep(0.05)
        assert not _pid_is_running(child_pid)
    finally:
        registry.close()
        if child_pid and _pid_is_running(child_pid):
            subprocess.run(
                ["taskkill.exe", "/PID", str(child_pid), "/T", "/F"],
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )


def test_start_gates_command_until_job_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_backend = os_env_module.get_backend("windows_jobobject")

    class _DelayedBackend:
        def post_spawn(self, policy: object, pid: int) -> object:
            # Make the historical post-spawn race deterministic: an ungated
            # command has enough time to create a child and let its root exit.
            time.sleep(0.5)
            return real_backend.post_spawn(policy, pid)  # type: ignore[arg-type]

    monkeypatch.setattr(os_env_module, "get_backend", lambda _name: _DelayedBackend())

    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    child_pid_path = tmp_path / "escaped-child.pid"
    child_source = "import time; time.sleep(60)"
    parent_source = (
        "import pathlib, subprocess, sys; "
        f"p=subprocess.Popen([sys.executable, '-c', {child_source!r}]); "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(p.pid))"
    )
    child_pid = 0
    try:
        started = registry.start(_python_command(parent_source))
        assert "error" not in started
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_pid_path.exists():
            time.sleep(0.05)
        child_pid = int(child_pid_path.read_text())

        registry.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _pid_is_running(child_pid):
            time.sleep(0.05)
        assert not _pid_is_running(child_pid)
    finally:
        registry.close()
        if child_pid and _pid_is_running(child_pid):
            subprocess.run(
                ["taskkill.exe", "/PID", str(child_pid), "/T", "/F"],
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )


def test_start_fails_closed_before_command_when_job_assignment_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnavailableBackend:
        @staticmethod
        def post_spawn(_policy: object, _pid: int) -> None:
            return None

    monkeypatch.setattr(os_env_module, "get_backend", lambda _name: _UnavailableBackend())
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    sentinel = tmp_path / "must-not-run.txt"
    try:
        result = registry.start(
            _python_command(f"from pathlib import Path; Path({str(sentinel)!r}).touch()")
        )
        assert result == {"error": "managed_process_containment_unavailable"}
        time.sleep(0.2)
        assert not sentinel.exists()
    finally:
        registry.close()


def test_start_keeps_user_command_out_of_module_launcher_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_module_spawn_argv = os_env_module.module_spawn_argv
    observed_argv: list[str] = []

    def _capture_module_argv(module: str, args: list[str]) -> tuple[list[str], Path | None]:
        argv, token_path = real_module_spawn_argv(module, args)
        observed_argv.extend(argv)
        return argv, token_path

    monkeypatch.setattr(os_env_module, "module_spawn_argv", _capture_module_argv)
    registry = _ManagedProcessRegistry(cwd=tmp_path, shell_path=os.environ["COMSPEC"])
    private_marker = "must-not-appear-in-wrapper-argv"
    try:
        result = registry.start(_python_command(f"print({private_marker!r})"))
        assert "error" not in result
        assert private_marker not in "\0".join(observed_argv)
        assert observed_argv[-2:] == ["omnigent.inner.os_env", "managed-process-launch"]
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_caller_process_environment_keeps_handle_across_helper_requests(
    tmp_path: Path,
) -> None:
    environment = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="windows_jobobject"),
        )
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    shell_name = Path(environment.shell_path).name.lower()
    command = (
        _python_command("import time; print('helper-ready', flush=True); time.sleep(60)")
        if shell_name in ("cmd.exe", "cmd")
        else "printf 'helper-ready\\n'; sleep 60"
    )
    started = await environment.process_start(command)
    handle_id = str(started["handle_id"])
    try:
        deadline = time.monotonic() + 8
        logs: dict[str, object] = {}
        while time.monotonic() < deadline:
            logs = await environment.process_logs(handle_id, max_chars=1000)
            if "helper-ready" in str(logs.get("output", "")).splitlines():
                break
            await asyncio.sleep(0.05)
        assert "helper-ready" in str(logs["output"]).splitlines()
        assert (await environment.process_status(handle_id))["state"] == "running"
        assert (await environment.process_stop(handle_id))["state"] == "stopped"
    finally:
        environment.close()
