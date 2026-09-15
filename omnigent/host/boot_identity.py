"""Read kernel boot identities; these are evidence, not process cleanup receipts.

WSL can launch Windows processes, so its Linux identity alone is insufficient.
No clocks, environment overrides, caller commands or persisted cached IDs are used.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_OID, UUID, uuid5

BootScope = Literal["linux", "windows", "wsl"]

# Win32_OperatingSystem.LastBootUpTime is the documented time Windows last
# restarted. Emit invariant UTC ticks so native Windows and WSL observe the
# exact same value without locale or time-zone differences.
_WINDOWS_BOOT_QUERY = r"""
$ErrorActionPreference = 'Stop'
$boot = (Get-CimInstance -ClassName Win32_OperatingSystem).LastBootUpTime
[Console]::Write($boot.ToUniversalTime().Ticks.ToString([Globalization.CultureInfo]::InvariantCulture))
"""

_WINDOWS_POWERSHELL = "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_WSL_WINDOWS_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_MIN_WINDOWS_TICKS = 630822816000000000  # 2000-01-01T00:00:00Z
_MAX_WINDOWS_TICKS = 3155378975999999999  # DateTime.MaxValue


def parse_boot_uuid(value: object) -> str | None:
    """Normalize a nonzero UUID, treating absent/malformed evidence as unknown."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = UUID(value.strip())
    except ValueError:
        return None
    return str(parsed) if parsed.int else None


def _read_kernel_file(path: str) -> str | None:
    try:
        with Path(path).open(encoding="ascii") as stream:
            return stream.read(256).strip()
    except (OSError, UnicodeError):
        return None


def _read_linux_kernel_boot_id() -> str | None:
    return parse_boot_uuid(_read_kernel_file("/proc/sys/kernel/random/boot_id"))


def _windows_boot_uuid(value: object) -> str | None:
    """Encode a bounded documented Windows restart time as a wire UUID."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    try:
        ticks = int(value)
    except ValueError:
        return None
    if not _MIN_WINDOWS_TICKS <= ticks <= _MAX_WINDOWS_TICKS:
        return None
    return str(uuid5(NAMESPACE_OID, f"windows-last-boot-ticks:{value}"))


def _query_windows_boot_id(executable: str) -> str | None:
    try:
        result = subprocess.run(
            [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINDOWS_BOOT_QUERY,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    return _windows_boot_uuid(result.stdout.strip()) if result.returncode == 0 else None


def _read_windows_kernel_boot_id() -> str | None:
    return _query_windows_boot_id(_WINDOWS_POWERSHELL)


def _read_wsl_windows_boot_id() -> str | None:
    return _query_windows_boot_id(_WSL_WINDOWS_POWERSHELL)


def read_boot_identity() -> tuple[BootScope | None, str | None, str | None]:
    """Return (scope, native kernel UUID, Windows UUID for WSL).

    Missing evidence remains explicit. Nonstandard WSL Windows mount paths are
    unsupported rather than falling back to PATH or user-controlled commands.
    """
    if sys.platform == "win32":
        return "windows", _read_windows_kernel_boot_id(), None
    if sys.platform != "linux":
        return None, None, None
    release = _read_kernel_file("/proc/sys/kernel/osrelease")
    if release is None or release == "":
        return None, None, None
    assert isinstance(release, str)
    kernel_boot_id = _read_linux_kernel_boot_id()
    if "microsoft" in release.lower():
        return "wsl", kernel_boot_id, _read_wsl_windows_boot_id()
    return "linux", kernel_boot_id, None
