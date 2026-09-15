"""Exercise isolated installer QA cleanup with a real external helper."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process tree fixture")
def test_cleanup_includes_helpers_outside_install_directory(tmp_path: Path) -> None:
    helper = Path(__file__).parents[2] / "qa/windows/stop_owned_process_tree.ps1"
    executable = tmp_path / "owned-parent.exe"
    system_cmd = shutil.which("cmd.exe")
    assert system_cmd
    shutil.copy2(system_cmd, executable)
    parent = subprocess.Popen(
        [str(executable), "/d", "/c", "ping.exe -n 120 127.0.0.1 >nul"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        query = (
            f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={parent.pid}' "
            "| Select-Object -ExpandProperty ProcessId"
        )
        deadline = time.monotonic() + 10
        children = []
        while not children and time.monotonic() < deadline:
            children = subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-Command", query], text=True
            ).split()
        assert children, "Fixture did not start its external child"
        command = (
            ". '" + str(helper).replace("'", "''") + "'; "
            "Stop-OwnedProcessTree -RootDirectory '" + str(tmp_path).replace("'", "''") + "'; "
            "$left = @(Get-CimInstance Win32_Process | Where-Object { "
            f"$_.ProcessId -in @({','.join(children)}) " + "}); "
            "if ($left.Count) { throw 'External helper survived cleanup' }"
        )
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command], check=True, timeout=40
        )
        parent.wait(timeout=5)
    finally:
        if parent.poll() is None:
            subprocess.run(["taskkill", "/PID", str(parent.pid), "/T", "/F"], capture_output=True)
