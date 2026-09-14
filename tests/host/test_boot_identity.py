"""Boot identity is optional evidence, independent of runner liveness."""

import io
import json
from unittest.mock import Mock

import pytest

from omnigent.host import boot_identity, connect
from omnigent.host.frames import (
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from tests.host.test_stop_confirmation import status, track

BOOT_ID = "bd373b3b-1cb0-4ba0-9a2b-d3243373390c"
NEXT_BOOT_ID = "b617897a-ccfb-4fb5-bbf5-45298d3bd785"
WINDOWS_LAST_BOOT_TICKS = "638930203940000000"
WINDOWS_LAST_BOOT_ID = "b8093991-0135-5dfe-940b-e4c3a942cba1"


def test_linux_identity_reads_fresh_bounded_kernel_file(monkeypatch):
    streams = [io.StringIO(BOOT_ID + "\n"), io.StringIO(NEXT_BOOT_ID + "\n")]
    opened = Mock(side_effect=streams)
    monkeypatch.setattr(boot_identity.Path, "open", opened)
    assert boot_identity._read_linux_kernel_boot_id() == BOOT_ID
    assert boot_identity._read_linux_kernel_boot_id() == NEXT_BOOT_ID
    assert opened.call_count == 2


@pytest.mark.parametrize("value", ["", "not-a-uuid", "x" * 4096, "0" * 32])
def test_invalid_kernel_file_is_unknown(monkeypatch, value):
    monkeypatch.setattr(boot_identity.Path, "open", Mock(return_value=io.StringIO(value)))
    assert boot_identity._read_linux_kernel_boot_id() is None


def test_unavailable_kernel_file_is_unknown(monkeypatch):
    monkeypatch.setattr(boot_identity.Path, "open", Mock(side_effect=OSError("unavailable")))
    assert boot_identity._read_linux_kernel_boot_id() is None


def test_unsupported_platform_never_reads_linux_boot_identity(monkeypatch):
    opened = Mock(side_effect=AssertionError("must not read procfs"))
    monkeypatch.setattr(boot_identity.sys, "platform", "darwin")
    monkeypatch.setattr(boot_identity.Path, "open", opened)
    assert boot_identity.read_boot_identity() == (None, None, None)
    opened.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["alive", "dead", "unknown"])
async def test_status_preserves_liveness_and_attaches_current_boot(monkeypatch, tmp_path, verdict):
    host, proc, _ = track(tmp_path)
    if verdict == "dead":
        proc.returncode = 0
    elif verdict == "unknown":
        host._runners.clear()
    monkeypatch.setattr(connect, "read_boot_identity", lambda: ("wsl", BOOT_ID, NEXT_BOOT_ID))
    result = await host._handle_runner_status(
        HostRunnerStatusFrame("status", "runner", include_boot_identity=True)
    )
    assert result.status == verdict
    assert result.kernel_boot_id == BOOT_ID
    assert result.boot_scope == "wsl"
    assert result.windows_boot_id == NEXT_BOOT_ID


@pytest.mark.asyncio
async def test_ordinary_status_does_not_wait_for_boot_probe(monkeypatch, tmp_path):
    host, _, _ = track(tmp_path)
    read = Mock(side_effect=AssertionError("ordinary liveness must not query boot identities"))
    monkeypatch.setattr(connect, "read_boot_identity", read)
    result = await status(host)
    assert result.status == "alive"
    assert result.kernel_boot_id is None
    read.assert_not_called()


def test_boot_identity_request_is_opt_in_and_round_trips():
    requested = HostRunnerStatusFrame("request", "runner", include_boot_identity=True)
    assert decode_host_frame(encode_host_frame(requested)) == requested
    for value in (None, "true", 1, {}):
        payload = {"kind": "host.runner_status", "request_id": "request", "runner_id": "runner"}
        if value is not None:
            payload["include_boot_identity"] = value
        decoded = decode_host_frame(json.dumps(payload))
        assert isinstance(decoded, HostRunnerStatusFrame)
        assert decoded.include_boot_identity is False


def test_boot_identity_frame_round_trip():
    original = HostRunnerStatusResultFrame(
        "request",
        "unknown",
        kernel_boot_id=BOOT_ID,
        boot_scope="wsl",
        windows_boot_id=NEXT_BOOT_ID,
    )
    assert decode_host_frame(encode_host_frame(original)) == original


@pytest.mark.parametrize("value", [None, "broken", 42, [], {}, "0" * 32])
def test_legacy_or_invalid_wire_identity_is_unknown(value):
    payload = {"kind": "host.runner_status_result", "request_id": "request", "status": "alive"}
    if value is not None:
        payload["kernel_boot_id"] = value
    decoded = decode_host_frame(json.dumps(payload))
    assert isinstance(decoded, HostRunnerStatusResultFrame)
    assert decoded.status == "alive"
    assert decoded.kernel_boot_id is None
    assert decoded.boot_scope is None
    assert decoded.windows_boot_id is None


@pytest.mark.parametrize(
    "release,scope", [("6.1-generic", "linux"), ("6.6.87.2-microsoft-standard-WSL2", "wsl")]
)
def test_linux_scope_requires_readable_kernel_release(monkeypatch, release, scope):
    monkeypatch.setattr(boot_identity.sys, "platform", "linux")
    monkeypatch.setattr(boot_identity, "_read_kernel_file", lambda path: release)
    monkeypatch.setattr(boot_identity, "_read_linux_kernel_boot_id", lambda: BOOT_ID)
    windows = Mock(return_value=NEXT_BOOT_ID)
    monkeypatch.setattr(boot_identity, "_read_wsl_windows_boot_id", windows)
    assert boot_identity.read_boot_identity() == (
        scope,
        BOOT_ID,
        NEXT_BOOT_ID if scope == "wsl" else None,
    )
    assert windows.call_count == (1 if scope == "wsl" else 0)


def test_unreadable_scope_does_not_claim_native_linux(monkeypatch):
    monkeypatch.setattr(boot_identity.sys, "platform", "linux")
    monkeypatch.setattr(boot_identity, "_read_kernel_file", lambda path: None)
    assert boot_identity.read_boot_identity() == (None, None, None)


def test_native_windows_identity(monkeypatch):
    monkeypatch.setattr(boot_identity.sys, "platform", "win32")
    monkeypatch.setattr(boot_identity, "_read_windows_kernel_boot_id", lambda: BOOT_ID)
    assert boot_identity.read_boot_identity() == ("windows", BOOT_ID, None)


def test_native_windows_identity_tracks_documented_last_restart(monkeypatch):
    """A stable internal boot-environment GUID must not hide a real restart."""
    monkeypatch.setattr(
        boot_identity.subprocess,
        "run",
        Mock(return_value=Mock(returncode=0, stdout=WINDOWS_LAST_BOOT_TICKS)),
    )
    assert boot_identity._read_windows_kernel_boot_id() == WINDOWS_LAST_BOOT_ID


@pytest.mark.parametrize("output", ["invalid", "", BOOT_ID + "\nextra"])
def test_wsl_query_rejects_malformed_output(monkeypatch, output):
    run = Mock(return_value=Mock(returncode=0, stdout=output))
    monkeypatch.setattr(boot_identity.subprocess, "run", run)
    assert boot_identity._read_wsl_windows_boot_id() is None
    assert run.call_args.kwargs["timeout"] == 5
    assert run.call_args.args[0][0].startswith("/mnt/c/Windows/System32/")


def test_wsl_query_reads_documented_restart_and_missing_dependency_fails_closed(monkeypatch):
    run = Mock(return_value=Mock(returncode=0, stdout=WINDOWS_LAST_BOOT_TICKS + "\n"))
    monkeypatch.setattr(boot_identity.subprocess, "run", run)
    assert boot_identity._read_wsl_windows_boot_id() == WINDOWS_LAST_BOOT_ID
    run.side_effect = FileNotFoundError()
    assert boot_identity._read_wsl_windows_boot_id() is None
    run.side_effect = boot_identity.subprocess.TimeoutExpired("powershell", 5)
    assert boot_identity._read_wsl_windows_boot_id() is None


@pytest.mark.parametrize(
    "returncode,output,expected",
    [
        (0, WINDOWS_LAST_BOOT_TICKS, WINDOWS_LAST_BOOT_ID),
        (-1, WINDOWS_LAST_BOOT_TICKS, None),
        (0, "", None),
        (0, "1", None),
        (0, str(boot_identity._MAX_WINDOWS_TICKS + 1), None),
    ],
)
def test_windows_query_requires_successful_bounded_restart_time(
    monkeypatch, returncode, output, expected
):
    run = Mock(return_value=Mock(returncode=returncode, stdout=output))
    monkeypatch.setattr(boot_identity.subprocess, "run", run)
    assert boot_identity._read_windows_kernel_boot_id() == expected
    assert run.call_args.kwargs["timeout"] == 5
    assert run.call_args.args[0][0] == boot_identity._WINDOWS_POWERSHELL


def test_wsl_missing_windows_evidence_stays_wsl(monkeypatch):
    monkeypatch.setattr(boot_identity.sys, "platform", "linux")
    monkeypatch.setattr(boot_identity, "_read_kernel_file", lambda path: "microsoft-WSL2")
    monkeypatch.setattr(boot_identity, "_read_linux_kernel_boot_id", lambda: BOOT_ID)
    monkeypatch.setattr(boot_identity, "_read_wsl_windows_boot_id", lambda: None)
    assert boot_identity.read_boot_identity() == ("wsl", BOOT_ID, None)
