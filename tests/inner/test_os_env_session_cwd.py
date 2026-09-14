"""Session workspace must become the OSEnvironment root for ACP fs delegation."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import create_os_environment, os_env_with_session_cwd


def test_overlay_none_spec_stays_none() -> None:
    assert os_env_with_session_cwd(None, "/work/space") is None


def test_overlay_without_session_cwd_is_identity() -> None:
    spec = OSEnvSpec(type="caller_process", cwd=None)
    assert os_env_with_session_cwd(spec, None) is spec
    assert os_env_with_session_cwd(spec, "") is spec


def test_overlay_fills_missing_cwd(tmp_path: Path) -> None:
    spec = OSEnvSpec(type="caller_process", cwd=None)
    out = os_env_with_session_cwd(spec, str(tmp_path))
    assert out is not None
    assert Path(out.cwd or "").resolve() == tmp_path.resolve()


def test_overlay_treats_dot_as_session_workspace(tmp_path: Path) -> None:
    spec = OSEnvSpec(type="caller_process", cwd=".")
    out = os_env_with_session_cwd(spec, str(tmp_path))
    assert out is not None
    assert Path(out.cwd or "").resolve() == tmp_path.resolve()


def test_overlay_resolves_relative_spec_cwd_against_session(tmp_path: Path) -> None:
    spec = OSEnvSpec(type="caller_process", cwd="subdir")
    out = os_env_with_session_cwd(spec, str(tmp_path))
    assert out is not None
    assert Path(out.cwd or "").resolve() == (tmp_path / "subdir").resolve()


def test_overlay_keeps_absolute_spec_cwd(tmp_path: Path) -> None:
    other = tmp_path / "agent-root"
    other.mkdir()
    spec = OSEnvSpec(type="caller_process", cwd=str(other))
    out = os_env_with_session_cwd(spec, str(tmp_path / "session"))
    assert out is spec
    assert out.cwd == str(other)


def test_create_os_environment_after_overlay_ignores_wrap_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "pulseboard"
    workspace.mkdir()
    (workspace / "SPEC.md").write_text("ok\n", encoding="utf-8")
    launch_dir = tmp_path / ".local" / "bin"
    launch_dir.mkdir(parents=True)
    monkeypatch.chdir(launch_dir)

    unfixed = create_os_environment(OSEnvSpec(type="caller_process", cwd=None))
    assert unfixed is not None
    assert unfixed.cwd.resolve() == launch_dir.resolve()

    spec = os_env_with_session_cwd(
        OSEnvSpec(type="caller_process", cwd=None, sandbox=OSEnvSandboxSpec(type="none")),
        str(workspace),
    )
    env = create_os_environment(spec)
    assert env is not None
    assert env.cwd.resolve() == workspace.resolve()
    env.close()
    unfixed.close()


@pytest.mark.asyncio
async def test_acp_fs_delegation_roots_at_session_cwd_not_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    launch_dir = tmp_path / ".local" / "bin"
    launch_dir.mkdir(parents=True)
    monkeypatch.chdir(launch_dir)

    captured: dict[str, str | None] = {}

    def _fake_create(spec: OSEnvSpec | None):
        captured["cwd"] = None if spec is None else spec.cwd
        return object()

    monkeypatch.setattr("omnigent.inner.acp_executor.create_os_environment", _fake_create)

    ex = AcpExecutor(
        AcpAgentConfig(command="x"),
        cwd=str(workspace),
        os_env=OSEnvSpec(type="caller_process", cwd=None),
    )
    await ex._ensure_os_environment()
    assert captured["cwd"] is not None
    assert Path(captured["cwd"]).resolve() == workspace.resolve()
