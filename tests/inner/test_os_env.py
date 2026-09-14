"""Unit tests for :mod:`omnigent.inner.os_env` helper-env construction."""

from __future__ import annotations

import asyncio
import base64
import locale
import os
import shutil
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from omnigent.inner import os_env as os_env_module
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    _child_shell_env,
    _HelperProcessClient,
    _project_root,
    _read_impl,
    _shell_impl,
    build_helper_env,
    create_os_environment,
)
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runner.identity import (
    OMNIGENT_SESSION_ENV_VALUE,
    OMNIGENT_SESSION_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)


def _inactive_policy() -> SandboxPolicy:
    """A ``sandbox.type: none`` policy (user opted out of sandboxing).

    :returns: An inactive :class:`SandboxPolicy` whose ``build_helper_env``
        branch mirrors the parent environment.
    """
    return SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def _active_policy() -> SandboxPolicy:
    """An active policy that drives ``build_helper_env``'s allowlist branch.

    ``build_helper_env`` only consults ``active`` and ``env_passthrough``;
    the ``backend_type`` is never activated here, so ``"none"`` is fine.

    :returns: An active :class:`SandboxPolicy`.
    """
    return SandboxPolicy(
        backend_type="none",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def test_build_helper_env_inactive_strips_binding_token() -> None:
    """``sandbox.type: none`` mirrors parent env MINUS the binding token.

    Opting out of sandboxing grants the agent broad
    file/network access, but it must NOT additionally leak the runner's
    control-plane auth secret. Asserts ``PATH`` survives (the opt-out
    still mirrors the parent env) while the token is dropped.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }

    env = build_helper_env(parent, _inactive_policy())

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"


def test_build_helper_env_active_drops_binding_token() -> None:
    """The active allowlist branch never admits the binding token.

    The deny-by-default allowlist excludes the token's name, so even if
    it is present in the parent env it does not reach the helper.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }

    env = build_helper_env(parent, _active_policy())

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"  # PATH is in the default allowlist


def test_build_helper_env_active_passes_omnigent_session_marker() -> None:
    """The ``OMNIGENT`` session marker survives the active allowlist.

    The marker (set once on the runner process) must reach an agent's
    sandboxed shell so code running there can detect it is inside an
    Omnigent session, the way ``CLAUDE_CODE`` / ``CODEX`` are visible in
    their own agents' shells.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        OMNIGENT_SESSION_ENV_VAR: OMNIGENT_SESSION_ENV_VALUE,
    }

    env = build_helper_env(parent, _active_policy())

    assert env[OMNIGENT_SESSION_ENV_VAR] == OMNIGENT_SESSION_ENV_VALUE


# ---------------------------------------------------------------------------
# _shell_impl — timeout result shape
# ---------------------------------------------------------------------------


def test_shell_impl_timeout_includes_exit_code(tmp_path: Path) -> None:
    """Timed-out shell commands still return the documented result fields."""
    shell_path = (
        shutil.which("cmd.exe")
        if sys.platform == "win32"
        else (shutil.which("bash") or shutil.which("sh"))
    )
    assert shell_path is not None

    result = _shell_impl(
        command=f'"{sys.executable}" -c "import time; time.sleep(2)"',
        timeout=1,
        shell_path=shell_path,
        cwd=tmp_path,
    )

    assert result["stdout"] == ""
    assert result["stderr"] == ""
    assert result["exit_code"] is None
    assert result["timed_out"] is True
    assert result["error"] == "Command timed out after 1 seconds"


def test_shell_impl_replaces_undecodable_output_bytes(tmp_path: Path) -> None:
    """Bytes outside the locale encoding do not raise out of the helper.

    ``powershell.exe`` run through WSL interop prints the Windows code page
    into a UTF-8 locale; a strict decode surfaced as ``os_env helper
    exception: 'utf-8' codec can't decode byte 0x8c`` instead of a shell
    result (Aegis dogfood 2026-09-06). Undecodable bytes become U+FFFD and
    the rest of the output survives.
    """
    shell_path = (
        shutil.which("cmd.exe")
        if sys.platform == "win32"
        else (shutil.which("bash") or shutil.which("sh"))
    )
    assert shell_path is not None

    script = "import sys; sys.stdout.buffer.write(bytes.fromhex('6f6b3a8cff3a656e64'))"
    result = _shell_impl(
        command=f'"{sys.executable}" -c "{script}"',
        timeout=10,
        shell_path=shell_path,
        cwd=tmp_path,
    )

    assert "error" not in result
    assert result["exit_code"] == 0
    assert result["stdout"].startswith("ok:")
    assert result["stdout"].endswith(":end")
    if locale.getpreferredencoding(False).lower().replace("-", "") == "utf8":
        assert "�" in result["stdout"]


# ---------------------------------------------------------------------------
# _read_impl — binary file handling
# ---------------------------------------------------------------------------

_BINARY = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff"


def test_read_impl_binary_descriptor_for_agent(tmp_path: Path) -> None:
    """With no byte cap (agent ``sys_os_read`` path) binary is not inlined.

    The base64 payload would be useless to the model and could saturate the
    context window, so only a descriptor is returned.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["content"] == ""
    assert result["total_bytes"] == len(_BINARY)
    # Not truncated — the payload was deliberately omitted, not cut short.
    assert result["truncated"] is False
    assert "note" in result


def test_read_impl_binary_inlined_within_cap(tmp_path: Path) -> None:
    """A byte cap larger than the file inlines the whole payload, untruncated.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_binary_bytes=10 * 1024 * 1024)

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == _BINARY
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is False


def test_read_impl_binary_truncated_at_cap(tmp_path: Path) -> None:
    """A byte cap smaller than the file truncates and flags it.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_binary_bytes=4)

    assert base64.b64decode(result["content"]) == _BINARY[:4]
    assert result["returned_bytes"] == 4
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is True


def test_read_impl_force_binary_caps_utf8_bytes(tmp_path: Path) -> None:
    """Raw consumers can bypass text decoding without weakening path checks."""
    f = tmp_path / "ascii.bin"
    f.write_bytes(b"A" * 32)

    result = _read_impl(
        f,
        offset=1,
        limit=None,
        max_binary_bytes=8,
        force_binary=True,
    )

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == b"A" * 8
    assert result["total_bytes"] == 32
    assert result["truncated"] is True


def _make_large_binary(path: Path, size: int) -> None:
    """Write a sparse file with a binary prefix and a logical size of *size*.

    The 8 KB binary prefix forces the prefix-sniff to classify it binary; the
    ``truncate`` extends the (sparse) file to *size* without writing the bytes,
    so the test stays cheap while exercising a large logical file.

    :returns: None.
    """
    with path.open("wb") as fh:
        fh.write(b"\xff\xfe\x00\x01" * 2_048)  # 8 KB of non-UTF-8 bytes
        fh.truncate(size)


def test_read_impl_binary_descriptor_does_not_read_whole_file(tmp_path: Path) -> None:
    """The descriptor path is O(1): it stats the size, never reading content.

    Regression guard for inlining the whole file (``path.read_bytes()``) just
    to compute ``total_bytes`` — which would OOM on large workspace blobs.

    :returns: None.
    """
    size = 256 * 1024 * 1024  # 256 MB logical, only ~8 KB on disk
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["total_bytes"] == size
    assert result["content"] == ""
    # A full read would have allocated ~256 MB; bounded reads stay tiny.
    assert peak < 10 * 1024 * 1024


def test_read_impl_binary_cap_reads_only_the_cap(tmp_path: Path) -> None:
    """The byte-capped path reads at most ``max_binary_bytes``, not the file.

    :returns: None.
    """
    size = 256 * 1024 * 1024
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000, max_binary_bytes=16)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["returned_bytes"] == 16
    assert result["total_bytes"] == size
    assert result["truncated"] is True
    assert peak < 10 * 1024 * 1024


def test_read_impl_multibyte_char_straddling_sniff_boundary_is_text(tmp_path: Path) -> None:
    """A multi-byte char split across the 8 KB sniff boundary stays text.

    The incremental decoder must treat the truncated trailing sequence as
    *incomplete*, not invalid — otherwise valid UTF-8 would be misread as
    binary purely because of where the prefix happened to be cut.

    :returns: None.
    """
    # 8 KB sniff window cuts the 3-byte '€' (0xE2 0x82 0xAC) at byte 8191.
    text = "a" * 8_190 + "€" + "tail\n"
    f = tmp_path / "wide.txt"
    f.write_text(text, encoding="utf-8")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "utf-8"
    assert result["content"] == text


def test_read_impl_nul_byte_file_classified_binary(tmp_path: Path) -> None:
    """A NUL byte marks a file binary even though ``\\x00`` is valid UTF-8.

    UTF-16/NUL-laden files decode cleanly as UTF-8, so without an explicit NUL
    check they'd be misread as text and line-windowed into garbage.

    :returns: None.
    """
    # UTF-16-LE-style ASCII: every byte is valid UTF-8, but the interleaved
    # NULs make this binary.
    f = tmp_path / "utf16.bin"
    f.write_bytes(b"H\x00e\x00l\x00l\x00o\x00")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["total_bytes"] == 10


# ---------------------------------------------------------------------------
# _child_shell_env — omnigent's own package root must not leak onto the
# PYTHONPATH of agent shell commands (it would shadow the project's packages).
# ---------------------------------------------------------------------------


def test_child_shell_env_strips_project_root_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """omnigent's project root is removed; a project entry is preserved.

    The helper prepends its project root to ``PYTHONPATH`` so it can import
    omnigent at startup. Commands the agent runs must not inherit that entry,
    or omnigent's ``site-packages`` shadows the project venv's own packages.

    :returns: None.
    """
    project_entry = "/opt/venvs/proj/lib/python3.13/site-packages"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))

    env = _child_shell_env()

    assert env["PYTHONPATH"] == project_entry


def test_child_shell_env_drops_var_when_only_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the sole entry is omnigent's root, ``PYTHONPATH`` is unset.

    Leaving an empty ``PYTHONPATH`` would put the shell command's cwd on
    ``sys.path``; dropping the var entirely avoids that surprise.

    :returns: None.
    """
    monkeypatch.setenv("PYTHONPATH", str(_project_root()))

    env = _child_shell_env()

    assert "PYTHONPATH" not in env


def test_child_shell_env_noop_without_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``PYTHONPATH`` in the parent env means nothing to strip.

    :returns: None.
    """
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")

    env = _child_shell_env()

    assert "PYTHONPATH" not in env
    assert env["PATH"] == "/usr/bin"


@pytest.mark.windows_only
def test_child_shell_env_marks_preserved_pythonpath_for_wsl_translation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """System32 bash needs WSLENV to receive a Windows PYTHONPATH list."""

    project_entry = r"C:\projects\app\.venv\Lib\site-packages"
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(_project_root()), project_entry]),
    )
    monkeypatch.setenv("WSLENV", "EXISTING/u")

    env = _child_shell_env(os.path.join(os.environ["SYSTEMROOT"], "System32", "bash.exe"))

    assert env["PYTHONPATH"] == project_entry
    assert env["WSLENV"].split(":") == ["EXISTING/u", "PYTHONPATH/lp"]


# ---------------------------------------------------------------------------
# End-to-end: the real helper must not leak omnigent's package root into a
# sys_os_shell command's PYTHONPATH. Guards the wiring in _shell_impl, not
# just _child_shell_env in isolation.
# ---------------------------------------------------------------------------


def test_shell_command_does_not_see_omnigent_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell command's ``PYTHONPATH`` drops omnigent's root, keeps the rest.

    Spawns a real ``caller_process`` helper (``sandbox: none`` so it runs on
    every platform) with omnigent's root pre-seeded on ``PYTHONPATH`` — the
    same shape the helper spawn produces — and asserts the agent's command
    sees the sibling project entry but not omnigent's, so project subprocesses
    resolve their own packages.

    :returns: None.
    """
    project_entry = (
        os.path.join(
            os.environ.get("SYSTEMDRIVE", "C:") + os.sep,
            "opt",
            "venvs",
            "proj",
            "site-packages",
        )
        if os.name == "nt"
        else "/opt/venvs/proj/site-packages"
    )
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))

    os_env = create_os_environment(
        OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert os_env is not None
    shell_path = getattr(os_env, "shell_path", "")
    try:
        shell_name = Path(shell_path).name.lower()
        command = (
            "echo PP=%PYTHONPATH%" if shell_name in ("cmd", "cmd.exe") else "echo PP=$PYTHONPATH"
        )
        result = asyncio.run(os_env.shell(command))
    finally:
        os_env.close()

    out = result.get("stdout", "")
    expected_entry = project_entry
    if os_env_module._is_windows_wsl_bash(shell_path):
        drive, tail = os.path.splitdrive(project_entry)
        wsl_tail = tail.lstrip("\\/").replace("\\", "/")
        expected_entry = f"/mnt/{drive[0].lower()}/{wsl_tail}"
    assert expected_entry in out
    assert str(_project_root()) not in out


@pytest.mark.skipif(os.name != "nt", reason="Windows shell selection")
def test_windows_host_does_not_select_the_legacy_wsl_bash_launcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The Windows host stays usable when System32's WSL shim is on PATH."""
    legacy_bash = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "bash.exe")
    real_which = shutil.which

    def fake_which(name: str) -> str | None:
        if name == "bash":
            return legacy_bash
        if name == "sh":
            return None
        return real_which(name)

    monkeypatch.setattr(os_env_module.shutil, "which", fake_which)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    environment = create_os_environment(OSEnvSpec(type="caller_process", cwd=str(tmp_path)))
    assert environment is not None
    try:
        assert Path(environment.shell_path).name.lower() == "cmd.exe"
    finally:
        environment.close()


# ---------------------------------------------------------------------------
# Helper spawn — the Windows config file needs scratch space of its own
# ---------------------------------------------------------------------------


class _FakeProc:
    """``subprocess.Popen`` stand-in that stays alive and records its argv."""

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 4321
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


def _windows_helper_client(monkeypatch, tmp_path: Path) -> tuple[_HelperProcessClient, list]:
    """A helper client wired for Windows with an inactive sandbox.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory used as the helper cwd.
    :returns: The client and the list that collects spawned processes.
    """
    monkeypatch.setattr(os_env_module, "IS_WINDOWS", True)
    spawned: list[_FakeProc] = []

    def _fake_popen(argv, **kwargs):
        proc = _FakeProc(argv, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(os_env_module.subprocess, "Popen", _fake_popen)
    client = _HelperProcessClient(
        cwd=tmp_path,
        shell_path="cmd.exe",
        sandbox=_inactive_policy(),
    )
    return client, spawned


def test_windows_helper_gets_scratch_dir_without_an_active_sandbox(monkeypatch, tmp_path):
    """The Windows config file must not depend on a sandbox that cannot exist.

    Regression: the scratch dir was created only when ``sandbox.active``, but
    Windows has no sandbox backend, so it was always ``None`` there — and the
    Windows-only ``--config-file`` branch asserts on it. Every ``sys_os_shell``
    in the packaged Windows app died with a bare ``AssertionError``.
    """
    client, spawned = _windows_helper_client(monkeypatch, tmp_path)
    try:
        client._start_locked()
        assert client._tmpdir is not None and client._tmpdir.is_dir()
        argv = spawned[0].argv
        assert "--config-file" in argv
        config_file = Path(argv[argv.index("--config-file") + 1])
        assert config_file.parent == client._tmpdir
        assert config_file.is_file()
    finally:
        shutil.rmtree(client._tmpdir, ignore_errors=True)


def test_windows_helper_scratch_dir_is_not_handed_to_the_egress_proxy(monkeypatch, tmp_path):
    """The egress proxy binds a unix socket; it must stay POSIX-only.

    The scratch dir the config file needs is created *after* the egress gate
    precisely so that gate keeps seeing "no sandbox scratch dir" on Windows.
    """
    client, _spawned = _windows_helper_client(monkeypatch, tmp_path)
    client._egress_rules = ["example.com"]

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("the egress proxy must not start without a sandbox")

    monkeypatch.setattr(client, "_start_egress_proxy_locked", _must_not_run)
    try:
        client._start_locked()
    finally:
        shutil.rmtree(client._tmpdir, ignore_errors=True)


def test_shell_impl_timeout_kills_the_process_tree_instead_of_hanging(tmp_path: Path) -> None:
    """Dogfood 2026-09-03 P2-7: a grandchild holding the pipes used to hang the tool call."""
    shell_path = (
        shutil.which("cmd.exe")
        if sys.platform == "win32"
        else (shutil.which("bash") or shutil.which("sh"))
    )
    assert shell_path is not None
    # The shell starts python, which starts a grandchild that inherits stdout and
    # sleeps far longer than the timeout. Killing only the shell leaves the pipe
    # open and ``communicate()`` blocked for the grandchild's lifetime.
    inner = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)']); "
        "time.sleep(25)"
    )
    command = f'"{sys.executable}" -c "{inner}"'
    started = time.monotonic()
    result = _shell_impl(command=command, timeout=1, shell_path=shell_path, cwd=tmp_path)
    elapsed = time.monotonic() - started
    assert result["timed_out"] is True, result
    assert result["exit_code"] is None
    assert result["killed_process_tree"] is True
    assert elapsed < 15, f"tool call blocked for {elapsed:.1f}s after the timeout"


def test_wsl_interop_hint_only_for_exe_on_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import os_env as mod

    monkeypatch.setattr(mod, "IS_WINDOWS", False)
    monkeypatch.setattr(mod, "_WSL_INTEROP_MARKER", Path("/definitely/missing/marker"))
    assert mod._wsl_interop_hint("ffmpeg.exe -i a.mp4 out.mp4") is None
    marker = Path(__file__)
    monkeypatch.setattr(mod, "_WSL_INTEROP_MARKER", marker)
    hint = mod._wsl_interop_hint("ffmpeg.exe -i a.mp4 out.mp4")
    assert hint is not None and "wslpath -w" in hint
    assert mod._wsl_interop_hint("ffmpeg -i a.mp4 out.mp4") is None
