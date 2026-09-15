"""Host stop acknowledgements require observed process exit, using fake processes."""

import asyncio
import subprocess
import threading
from typing import cast

import pytest

from omnigent.host.connect import _RunnerHandle
from omnigent.host.frames import HostRunnerStatusFrame, HostStopRunnerFrame
from tests.host.test_connect import _make_host_process


class FakeProcess:
    pid = 12345

    def __init__(self, mode="terminate"):
        self.mode = mode
        self.returncode = None
        self.terminations = 0
        self.kills = 0

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminations += 1
        if self.mode == "error":
            raise OSError("stop refused")
        if self.mode == "terminate":
            self.returncode = -15

    def kill(self):
        self.kills += 1
        if self.mode == "kill":
            self.returncode = -9

    def wait(self, timeout):
        if self.mode == "lying-wait":
            return 0
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-runner", timeout)
        return self.returncode


def track(tmp_path, mode="terminate"):
    host = _make_host_process()
    proc = FakeProcess(mode)
    handle = _RunnerHandle(
        proc=cast(subprocess.Popen[bytes], proc), log_path=tmp_path / "runner.log"
    )
    host._runners["runner"] = handle
    return host, proc, handle


async def stop(host):
    return await host._handle_stop(HostStopRunnerFrame(request_id="stop", runner_id="runner"))


async def status(host):
    return await host._handle_runner_status(
        HostRunnerStatusFrame(request_id="status", runner_id="runner")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["never", "error", "lying-wait"])
async def test_live_or_failed_stop_retains_handle_for_retry(tmp_path, mode):
    host, proc, handle = track(tmp_path, mode)
    result = await stop(host)
    assert result.status == "failed"
    assert host._runners["runner"] is handle
    assert (await status(host)).status == "alive"
    assert (await stop(host)).status == "failed"
    assert host._runners["runner"] is handle
    proc.mode = "terminate"
    assert (await stop(host)).status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["terminate", "kill"])
async def test_only_confirmed_exit_is_stopped_and_repeat_has_death_proof(tmp_path, mode):
    host, proc, _ = track(tmp_path, mode)
    assert (await stop(host)).status == "stopped"
    assert proc.poll() is not None
    assert "runner" not in host._runners
    assert (await status(host)).status == "dead"
    assert (await stop(host)).status == "stopped"
    assert proc.terminations == 1


@pytest.mark.asyncio
async def test_unknown_runner_never_becomes_death_proof():
    host = _make_host_process()
    assert (await stop(host)).status == "failed"
    assert (await stop(host)).status == "failed"
    assert (await status(host)).status == "unknown"


@pytest.mark.asyncio
async def test_concurrent_stop_shares_work_and_watcher_does_not_restart(tmp_path, monkeypatch):
    host, proc, handle = track(tmp_path)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = host._stop_runner_proc

    def held(process):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        original(process)

    monkeypatch.setattr(host, "_stop_runner_proc", held)
    first = asyncio.create_task(stop(host))
    await entered.wait()
    assert host._runners["runner"] is handle
    second = asyncio.create_task(stop(host))
    release.set()
    results = await asyncio.gather(first, second)
    assert [result.status for result in results] == ["stopped", "stopped"]
    assert proc.terminations == 1


@pytest.mark.asyncio
async def test_intentional_exit_is_not_reported_while_handle_is_retained(tmp_path, monkeypatch):
    host, proc, handle = track(tmp_path)
    proc.returncode = -9
    handle.stop_requested = True

    async def no_crash(*args):
        raise AssertionError("Intentional stop must not report or restart as a crash")

    monkeypatch.setattr(host, "_report_runner_exit", no_crash)
    await host._watch_runner("runner")
    assert host._runners["runner"] is handle


@pytest.mark.asyncio
async def test_cancelled_request_keeps_shared_stop_until_confirmed(tmp_path, monkeypatch):
    host, proc, handle = track(tmp_path)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = host._stop_runner_proc

    def held(process):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        original(process)

    monkeypatch.setattr(host, "_stop_runner_proc", held)
    request = asyncio.create_task(stop(host))
    await entered.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert host._runners["runner"] is handle
    release.set()
    assert handle.stop_task is not None
    await handle.stop_task
    assert proc.poll() is not None
    assert (await stop(host)).status == "stopped"


@pytest.mark.asyncio
async def test_replacement_handle_is_not_removed_by_old_stop(tmp_path, monkeypatch):
    host, _, old = track(tmp_path)
    replacement = _RunnerHandle(
        proc=cast(subprocess.Popen[bytes], FakeProcess("never")), log_path=tmp_path / "new.log"
    )
    original = host._stop_runner_proc

    def replace(process):
        original(process)
        host._runners["runner"] = replacement

    monkeypatch.setattr(host, "_stop_runner_proc", replace)
    assert (await stop(host)).status == "failed"
    assert host._runners["runner"] is replacement
    assert replacement is not old
    assert "runner" not in host._stopped_runners


@pytest.mark.asyncio
async def test_pending_restart_prevents_premature_death_confirmation(tmp_path):
    host, _, handle = track(tmp_path)
    handle.restart_pending = True
    assert (await stop(host)).status == "failed"
    assert host._runners["runner"] is handle
    assert "runner" not in host._stopped_runners
    assert (await status(host)).status == "unknown"
    handle.restart_pending = False
    assert (await stop(host)).status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["restart", "replace"])
async def test_status_revalidates_binding_after_process_poll(tmp_path, monkeypatch, race):
    host, proc, handle = track(tmp_path)

    def stale_poll():
        if race == "restart":
            handle.restart_pending = True
        else:
            host._runners["runner"] = _RunnerHandle(
                proc=cast(subprocess.Popen[bytes], FakeProcess()),
                log_path=tmp_path / "replacement.log",
            )
        return -9

    monkeypatch.setattr(proc, "poll", stale_poll)
    assert (await status(host)).status == "unknown"


@pytest.mark.asyncio
async def test_death_tombstones_are_bounded_and_new_handle_wins(tmp_path):
    host = _make_host_process()
    for index in range(1030):
        runner_id = f"runner-{index}"
        proc = FakeProcess()
        proc.returncode = 0
        host._runners[runner_id] = _RunnerHandle(
            proc=cast(subprocess.Popen[bytes], proc), log_path=tmp_path / "unused.log"
        )
        result = await host._handle_stop(
            HostStopRunnerFrame(request_id="stop", runner_id=runner_id)
        )
        assert result.status == "stopped"
    assert len(host._stopped_runners) == 1024
    assert "runner-0" not in host._stopped_runners
    host._runners["runner-1029"] = _RunnerHandle(
        proc=cast(subprocess.Popen[bytes], FakeProcess("never")), log_path=tmp_path / "unused.log"
    )
    result = await host._handle_runner_status(
        HostRunnerStatusFrame(request_id="status", runner_id="runner-1029")
    )
    assert result.status == "alive"
