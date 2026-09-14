"""Tests for the single point that re-invokes this program as a subprocess.

The bug these guard against shipped three times: a call site hand-rolled
``[sys.executable, "-m", "<module>"]``, which is invalid under the packaged
desktop backend because ``sys.executable`` is then the PyInstaller-frozen
``FamiliarStudioBackend`` executable — not an interpreter, no ``-m``. The
frozen entry point receives that literal argv and dies with::

    ValueError: '--familiar-launch-token-file' is not in list
    RuntimeError: --familiar-launch-token-file is required

Two call sites were fixed individually (PR #29, PR #30/#31); the site that
actually failed in the field —
:meth:`~omnigent.runtime.harnesses.process_manager.HarnessProcessManager._spawn_harness_process`
spawning ``omnigent.runtime.harnesses._runner`` — was not, and neither was the
host-daemon spawn in ``omnigent.cli``.

:func:`test_no_hand_rolled_module_spawns` is the test that makes a fourth
recurrence impossible: it fails on any new hand-rolled module spawn.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent import _packaged_entry
from omnigent._packaged_entry import (
    LAUNCH_TOKEN_FILE_ARG,
    MODULE_ENTRY_ARG,
    PACKAGED_ENTRY_MODULES,
    LaunchTokenProtectionError,
    module_spawn_argv,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRY_SCRIPT = REPO_ROOT / "scripts" / "desktop_backend_entry.py"


# --------------------------------------------------------------------------
# The regression that was missed three times.
# --------------------------------------------------------------------------


def test_harness_spawn_uses_module_entry_when_packaged(monkeypatch):
    """The harness spawn must not emit a ``-m`` argv under the packaged build.

    This is the exact site whose argv produced the crash in the field: the
    runner spawning ``omnigent.runtime.harnesses._runner`` for a 'grok'
    harness. Before the fix this returned ``[<exe>, "-P", "-m", ...]``, which
    the frozen entry point cannot execute.
    """
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", False)
    runner_argv = [
        "--harness",
        "grok",
        "--module",
        "omnigent.inner.grok_harness",
        "--conversation-id",
        "1857ce5cbae148c4a540f666275ed67b",
        "--parent-pid",
        "4242",
    ]
    argv, token_path = module_spawn_argv("omnigent.runtime.harnesses._runner", runner_argv)
    try:
        assert "-m" not in argv, f"packaged spawn must not use -m: {argv}"
        assert "-P" not in argv
        assert argv[0] == sys.executable
        assert argv[1] == LAUNCH_TOKEN_FILE_ARG
        assert argv[2] == str(token_path)
        assert argv[3] == MODULE_ENTRY_ARG
        assert argv[4] == "omnigent.runtime.harnesses._runner"
        # The harness flags must survive untouched, in order, after dispatch.
        assert argv[5:] == runner_argv
        assert token_path is not None and token_path.exists()
    finally:
        if token_path is not None:
            token_path.unlink(missing_ok=True)


def test_local_tool_runner_spawn_uses_module_entry_when_packaged(monkeypatch):
    """The frozen backend dispatches the local-tool runner as a module."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", False)

    argv, token_path = module_spawn_argv("omnigent.tools._runner")
    try:
        assert "-m" not in argv
        assert argv[0] == sys.executable
        assert argv[1] == LAUNCH_TOKEN_FILE_ARG
        assert argv[2] == str(token_path)
        assert argv[3:] == [MODULE_ENTRY_ARG, "omnigent.tools._runner"]
        assert token_path is not None and token_path.exists()
    finally:
        if token_path is not None:
            token_path.unlink(missing_ok=True)


def test_host_daemon_spawn_uses_module_entry_when_packaged(monkeypatch):
    """The host-daemon spawn was broken the same way; it is covered too."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", False)
    argv, token_path = module_spawn_argv("omnigent.host._daemon_entry", ["--local"])
    try:
        assert "-m" not in argv
        assert argv[3:] == [MODULE_ENTRY_ARG, "omnigent.host._daemon_entry", "--local"]
    finally:
        if token_path is not None:
            token_path.unlink(missing_ok=True)


def test_dev_spawn_is_unchanged(monkeypatch):
    """Outside the packaged build the ordinary ``-P -m`` command is preserved."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", False)
    argv, token_path = module_spawn_argv(
        "omnigent.runtime.harnesses._runner", ["--harness", "grok"]
    )
    assert token_path is None
    assert argv == [
        sys.executable,
        "-P",
        "-m",
        "omnigent.runtime.harnesses._runner",
        "--harness",
        "grok",
    ]


# --------------------------------------------------------------------------
# The guard that stops a fourth recurrence.
# --------------------------------------------------------------------------

#: Modules whose ``sys.executable -m`` spawns are not reachable from the
#: packaged desktop backend, with the reason each is exempt.
_ALLOWED_HAND_ROLLED = {
    # Test-only uvicorn harnesses for the runner transports; never packaged.
    ("omnigent/runner/transports/uds.py", "uvicorn"),
    ("omnigent/runner/transports/tcp.py", "uvicorn"),
    # Self-upgrade via pip. Disabled in the packaged app, which is updated by
    # the Electron updater, not by pip.
    ("omnigent/update_check.py", "pip"),
    # Zygote forkserver: explicitly disabled when packaged, see
    # HostProcess.__init__'s IS_PACKAGED_DESKTOP_BACKEND gate.
    ("omnigent/host/runner_zygote.py", "omnigent.runner._zygote"),
    # tmux REPL pane, POSIX-only and not part of the packaged backend.
    ("omnigent/repl/_tmux_pane.py", "omnigent.cli"),
    # Detached Slack integration process, launched from a real install only.
    ("omnigent/integration_daemon.py", "omnigent_slack"),
    # Same Slack bot argv, built in the CLI. The module name is a constant
    # reference rather than a literal, so it reads as "<unknown>" here.
    ("omnigent/cli.py", "<unknown>"),
    # Installing an optional extra with pip. The packaged app ships its extras
    # baked in and never installs at runtime.
    ("omnigent/onboarding/extra_install.py", "pip"),
    # A persisted launchd/systemd command, not a packaged child spawn. User
    # services are supported only on macOS/Linux, while the self-contained
    # backend is launched only by the Windows Electron shell; a one-use token
    # bound to the installer PID would also be invalid when the service starts
    # later under its manager.
    ("omnigent/host/service.py", "omnigent.host.service_entry"),
}


def _is_sys_executable(node: ast.AST) -> bool:
    """Whether ``node`` is the expression ``sys.executable``."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "executable"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _string_parts(node: ast.AST):
    """Yield every string literal reachable from ``node``.

    Covers plain constants, the literal chunks of an f-string, and implicit
    concatenation, so a ``-m`` hidden inside an f-string still registers.
    """
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            yield sub.value


def _spawn_operands(node: ast.List | ast.Call):
    """The argv-ish operand list of a spawn expression, or ``None``.

    Two shapes carry a spawn argv, and the packaged-backend bug has appeared
    in both:

    * a list literal — ``[sys.executable, "-P", "-m", module, ...]`` — passed
      to ``subprocess.Popen``/``run`` or built up and passed later; and
    * a call's own positional arguments — ``create_subprocess_exec(
      sys.executable, "-P", "-m", module, ...)``, which is an ``ast.Call``
      and not an ``ast.List`` at all.

    The original crash this whole change exists to fix was the second shape.
    A scanner that only understood the first shape reported a clean tree while
    the packaged app was broken in production, so both are handled here.
    """
    if isinstance(node, ast.List):
        return node.elts
    if isinstance(node, ast.Call):
        # Starred args (``*runner_argv``) contribute no literals of their own;
        # walking the arg expressions still finds any inline list they wrap.
        return node.args
    return None


def _iter_module_spawns():
    """Yield ``(relpath, lineno, module)`` for each ``sys.executable`` + ``-m`` spawn.

    Reports any list literal or call that mentions ``sys.executable`` and
    carries a ``"-m"`` string anywhere in its operands, naming the module that
    follows the ``-m`` when it is a literal.
    """
    for path in sorted((REPO_ROOT / "omnigent").rglob("*.py")):
        if path.name == "_packaged_entry.py":
            continue  # the shared helper itself; this IS the correct spawn point
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        seen: set[tuple[int, str]] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.List | ast.Call):
                continue
            operands = _spawn_operands(node)
            if not operands:
                continue
            if not any(_is_sys_executable(operand) for operand in operands):
                continue
            # "-m" need not be the second element: a spawn may pass -P, -I, or
            # other interpreter flags first.
            consts: list[str] = []
            for operand in operands:
                consts.extend(_string_parts(operand))
            if "-m" not in consts:
                continue
            index = consts.index("-m")
            module = consts[index + 1] if index + 1 < len(consts) else "<unknown>"
            key = (node.lineno, module)
            if key in seen:
                continue  # a Popen(<list literal>) matches as both call and list
            seen.add(key)
            yield (path.relative_to(REPO_ROOT).as_posix(), node.lineno, module)


def test_no_hand_rolled_module_spawns():
    """No new ``[sys.executable, "-m", ...]`` outside the shared helper.

    This is the test that actually prevents the bug class from coming back.
    A new spawn site must either call
    :func:`omnigent._packaged_entry.module_spawn_argv` — and so be correct
    under the packaged build automatically — or be added to
    ``_ALLOWED_HAND_ROLLED`` with a written reason why the packaged desktop
    backend can never reach it.
    """
    offenders = [
        (rel, lineno, module)
        for rel, lineno, module in _iter_module_spawns()
        if (rel, module) not in _ALLOWED_HAND_ROLLED
    ]
    assert not offenders, (
        "These sites re-invoke sys.executable with -m, which crashes the "
        "packaged desktop backend (sys.executable is the frozen exe, which "
        "has no -m). Route them through "
        "omnigent._packaged_entry.module_spawn_argv(), or add an entry to "
        "_ALLOWED_HAND_ROLLED explaining why the packaged build cannot reach "
        "them:\n"
        + "\n".join(f"  {rel}:{lineno} -> -m {module}" for rel, lineno, module in offenders)
    )


# --------------------------------------------------------------------------
# The two copies of the protocol must not drift.
# --------------------------------------------------------------------------


def _entry_script_literal(name: str) -> str:
    match = re.search(rf'^{name} = "([^"]+)"$', ENTRY_SCRIPT.read_text(encoding="utf-8"), re.M)
    assert match, f"{name} not found in {ENTRY_SCRIPT}"
    return match.group(1)


def test_entry_script_flags_match():
    """``scripts/desktop_backend_entry.py`` cannot import the constants it mirrors."""
    assert _entry_script_literal("TOKEN_FILE_ARG") == LAUNCH_TOKEN_FILE_ARG
    assert _entry_script_literal("MODULE_ENTRY_ARG") == MODULE_ENTRY_ARG


def test_entry_script_module_allowlist_matches():
    """Both sides must agree on which modules are dispatchable, or a spawn 404s."""
    tree = ast.parse(ENTRY_SCRIPT.read_text(encoding="utf-8"))
    entry_modules = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "ENTRY_MODULES" for t in node.targets
        ):
            entry_modules = {
                e.value
                for e in ast.walk(node.value)
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    assert entry_modules == set(PACKAGED_ENTRY_MODULES)


def test_every_allowlisted_module_is_dispatchable():
    """Each allowlisted module must actually expose what the entry point calls."""
    import importlib

    for module in PACKAGED_ENTRY_MODULES:
        mod = importlib.import_module(module)
        attr = "cli" if module == "omnigent.cli" else "main"
        assert callable(getattr(mod, attr)), f"{module}.{attr} is not callable"


def test_unknown_module_is_rejected():
    """The allowlist is enforced on the emitting side too."""
    with pytest.raises(ValueError, match="not an allowlisted packaged entry module"):
        module_spawn_argv("os")


# --------------------------------------------------------------------------
# Token file lifecycle.
# --------------------------------------------------------------------------


def test_token_file_is_pid_bound(monkeypatch):
    """Format must be ``<64-hex>:<pid>`` — the entry point rejects anything else."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", False)
    import os

    _argv, token_path = module_spawn_argv("omnigent.runner._entry")
    assert token_path is not None
    try:
        raw = token_path.read_text(encoding="ascii")
        token, sep, pid = raw.partition(":")
        assert sep and re.fullmatch(r"[0-9a-f]{64}", token)
        assert int(pid) == os.getpid()
    finally:
        token_path.unlink(missing_ok=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits are not NTFS ACLs")
def test_token_file_is_owner_only_on_posix(monkeypatch):
    """The POSIX token file is unreadable to group and other users."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", False)

    _argv, token_path = module_spawn_argv("omnigent.runner._entry")
    assert token_path is not None
    try:
        assert token_path.stat().st_mode & 0o077 == 0
    finally:
        token_path.unlink(missing_ok=True)


def _redirect_launch_tokens_to(monkeypatch, tmp_path):
    real_mkstemp = _packaged_entry.tempfile.mkstemp
    monkeypatch.setattr(
        _packaged_entry.tempfile,
        "mkstemp",
        lambda **kw: real_mkstemp(dir=str(tmp_path), **kw),
    )


def test_windows_hardening_uses_process_token_sid_without_username(monkeypatch, tmp_path):
    """A filtered child env must not prevent ACL hardening for its actual SID."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", True)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(
        _packaged_entry,
        "_current_windows_user_sid",
        lambda: "S-1-5-21-111-222-333-1001",
        raising=False,
    )
    icacls_calls = []

    def capture_icacls(argv, **kwargs):
        icacls_calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(_packaged_entry.subprocess, "run", capture_icacls)
    _redirect_launch_tokens_to(monkeypatch, tmp_path)

    _argv, token_path = module_spawn_argv("omnigent.runner._entry")

    assert token_path is not None and token_path.exists()
    try:
        assert icacls_calls == [
            (
                [
                    "icacls.exe",
                    str(token_path),
                    "/inheritance:r",
                    "/grant:r",
                    "*S-1-5-21-111-222-333-1001:F",
                ],
                {
                    "check": True,
                    "capture_output": True,
                    "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
                },
            )
        ]
    finally:
        token_path.unlink(missing_ok=True)


def test_identity_failure_leaves_no_token_file(monkeypatch, tmp_path):
    """Fail-closed: unresolved process identity deletes the token before spawn."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", True)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(
        _packaged_entry,
        "_current_windows_user_sid",
        lambda: (_ for _ in ()).throw(OSError("process token unavailable")),
        raising=False,
    )
    _redirect_launch_tokens_to(monkeypatch, tmp_path)

    with pytest.raises(LaunchTokenProtectionError, match="process token unavailable"):
        module_spawn_argv("omnigent.runner._entry")
    assert list(tmp_path.iterdir()) == []


def test_unexpected_identity_failure_is_typed_and_leaves_no_token_file(monkeypatch, tmp_path):
    """Unexpected WinAPI binding errors stay typed and fail closed."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", True)
    monkeypatch.setattr(
        _packaged_entry,
        "_current_windows_user_sid",
        lambda: (_ for _ in ()).throw(AttributeError("WinDLL unavailable")),
    )
    _redirect_launch_tokens_to(monkeypatch, tmp_path)

    with pytest.raises(LaunchTokenProtectionError, match="WinDLL unavailable"):
        module_spawn_argv("omnigent.runner._entry")
    assert list(tmp_path.iterdir()) == []


def test_icacls_failure_leaves_no_token_file(monkeypatch, tmp_path):
    """Fail-closed: a rejected ACL reset deletes the token before spawn."""
    monkeypatch.setattr(_packaged_entry, "IS_PACKAGED_DESKTOP_BACKEND", True)
    monkeypatch.setattr(_packaged_entry, "IS_WINDOWS", True)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(
        _packaged_entry,
        "_current_windows_user_sid",
        lambda: "S-1-5-21-111-222-333-1001",
        raising=False,
    )
    monkeypatch.setattr(
        _packaged_entry.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(5, args[0])),
    )
    _redirect_launch_tokens_to(monkeypatch, tmp_path)

    with pytest.raises(LaunchTokenProtectionError, match="could not protect"):
        module_spawn_argv("omnigent.runner._entry")
    assert list(tmp_path.iterdir()) == []


def test_reaper_removes_token_file_after_child_exits(tmp_path):
    """A child that dies before consuming the token must not leak it."""
    token = tmp_path / "leftover.token"
    token.write_text("x")
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
    _packaged_entry._reap_token_file(proc, token)
    assert not token.exists()
