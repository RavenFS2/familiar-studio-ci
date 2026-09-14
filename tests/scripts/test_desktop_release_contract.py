"""Static contract checks for the Familiar Studio desktop build entrypoints."""

from __future__ import annotations

import json
from pathlib import Path

_ROOT = Path(__file__).parents[2]
_PACKAGE = json.loads((_ROOT / "web" / "electron" / "package.json").read_text())
_PACKAGE_NAME = _PACKAGE["name"]


def test_release_script_filters_the_current_desktop_workspace() -> None:
    script = (_ROOT / "scripts" / "desktop_release_build.ps1").read_text(encoding="utf-8")

    assert f"--filter {_PACKAGE_NAME} run build:win" in script
    assert "omnigent-desktop-electron" not in script


def test_windows_runbook_uses_the_current_desktop_workspace() -> None:
    runbook = (_ROOT / "docs" / "windows-desktop-dev.md").read_text(encoding="utf-8")

    assert f"pnpm --filter {_PACKAGE_NAME} run dev" in runbook
    assert f"pnpm --filter {_PACKAGE_NAME} run build:win" in runbook
    assert "omnigent-desktop-electron" not in runbook


def test_nsis_includes_install_and_uninstall_handlers_for_every_desktop_scheme() -> None:
    build = _PACKAGE["build"]
    hook = _ROOT / "web" / "electron" / build["nsis"]["include"]
    script = hook.read_text(encoding="utf-8")
    for protocol in build["protocols"]:
        for scheme in protocol["schemes"]:
            assert f'!insertmacro RegisterFamiliarProtocol "{scheme}"' in script
            assert f'!insertmacro UnregisterFamiliarProtocol "{scheme}"' in script
    # Runtime registry behavior is exercised by the isolated Windows installer job.
    assert "!macro customInstall" in script and "!macro customUnInstall" in script
