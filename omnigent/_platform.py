"""Central, dependency-light platform flags and OS-portability helpers.

omnigent grew up on Linux/macOS and bakes a number of POSIX assumptions into
process management, shells, and user identity. This module is the single place
that answers "which OS are we on?" and provides the small portable primitives
that the rest of the package uses instead of branching on :data:`os.name`
ad hoc.

Keep this module import-cheap and free of heavy/optional dependencies: it is
imported very early (and on Windows it must import before any POSIX-only module
would otherwise crash), so it must never pull in ``fcntl``/``termios``/``pty``
or anything platform-specific at module top level.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import logging
import ntpath
import os
import shlex
import shutil
import string
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

_logger = logging.getLogger(__name__)


# Common global install dirs for npm/homebrew CLIs, probed when a binary isn't
# on ``PATH``. The host daemon snapshots ``PATH`` at spawn and never refreshes
# it, so a CLI installed into an nvm/npm/homebrew bin dir that only interactive
# shell init puts on ``PATH`` is invisible to ``shutil.which``.
def _cli_fallback_dirs() -> tuple[Path, ...]:
    """Return the global install dirs to probe when a CLI isn't on ``PATH``.

    Includes nvm's version-specific bin dirs (``~/.nvm/versions/node/*/bin``),
    where npm global installs land under nvm — the common driver of a CLI that
    a foreground shell sees but the daemon's frozen ``PATH`` doesn't.
    """
    system_dirs = [Path("/usr/local/bin"), Path("/opt/homebrew/bin")]
    try:
        home = Path.home()
    except RuntimeError:
        # A deliberately stripped Windows child can lack USERPROFILE, HOME,
        # HOMEDRIVE and HOMEPATH. CLI discovery is best-effort and must not
        # turn that missing optional fallback root into an executor crash.
        return tuple(system_dirs)
    dirs = [
        home / ".local" / "bin",
        *system_dirs,
        home / ".npm-global" / "bin",
    ]
    # nvm keeps global bins per Node version; newest first so a current install
    # wins over a stale one. Sort by parsed numeric version (so v10 > v9, not
    # the lexicographic order in which "v10" < "v9").
    nvm_versions = home / ".nvm" / "versions" / "node"
    with suppress(OSError):
        version_dirs = [p for p in nvm_versions.iterdir() if p.is_dir()]
        version_dirs.sort(key=lambda p: _parse_node_version(p.name), reverse=True)
        dirs.extend(p / "bin" for p in version_dirs)
    return tuple(dirs)


def _cli_candidates(directory: Path, name: str) -> tuple[Path, ...]:
    """Filenames to probe for CLI *name* inside *directory*.

    On Windows the native installers drop ``<name>.exe``; the extensionless
    spelling is either absent or a POSIX wrapper script left by git-bash / WSL
    that ``CreateProcess`` cannot run (WinError 193). Probe the executable
    first so the ladder finds what PATH lookup would have.

    :param directory: A fallback install dir, e.g. ``~/.local/bin``.
    :param name: The binary name, e.g. ``"claude"``.
    :returns: Candidate paths, most-preferred first.
    """
    if IS_WINDOWS:
        return (directory / f"{name}.exe", directory / name)
    return (directory / name,)


def _parse_node_version(name: str) -> tuple[int, ...]:
    """Parse an nvm version dir name (e.g. ``"v20.5.0"``) into a sortable tuple.

    Non-numeric or malformed names sort lowest (empty tuple) so real versions
    win over anything unparseable.
    """
    parts = name.lstrip("v").split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return ()


#: File extensions Windows can execute directly via ``CreateProcess``.
#: Anything else ``PATH`` resolution hands back for a CLI name — in practice a
#: ``.cmd``/``.bat`` shim (WinGet's ``Links`` dir, npm's global bin) — is a
#: batch script, and running one costs more than an extra hop:
#:
#: - ``cmd.exe`` caps the WHOLE command line at 8191 characters, against 32767
#:   for a native image. The Claude Agent SDK passes the system prompt, the
#:   settings JSON and ``--allowedTools`` on argv, which clears 8191 on a
#:   normal session; the shim then fails with a bare exit code 1 and
#:   ``cmd.exe``'s own "command line too long" on stderr, so the harness
#:   reports a connect failure with no CLI output to explain it.
#: - ``claude-agent-sdk`` refuses to spawn a ``.bat``/``.cmd`` CLI on Windows
#:   outright (``_reject_windows_batch_cli``), so handing it a shim is a hard
#:   failure there regardless of length.
_WINDOWS_NATIVE_EXEC_SUFFIXES: tuple[str, ...] = (".exe", ".com")


def _is_windows_native_exe(path: str) -> bool:
    """Whether *path* names something ``CreateProcess`` can run directly.

    Extension-based on purpose: it is what Windows itself dispatches on, and
    it is the one property that distinguishes a native image from a batch
    shim without executing either.

    :param path: A resolved filesystem path, e.g. an absolute ``claude.exe``.
    :returns: True for a native executable extension.
    """
    return os.path.splitext(path)[1].lower() in _WINDOWS_NATIVE_EXEC_SUFFIXES


def resolve_cli_binary(
    name: str,
    *,
    env_var: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> str | None:
    """Resolve a CLI binary that may live off the process ``PATH``.

    Checks an optional ``env_var`` override first (an explicit path or a name
    on ``PATH``), then ``PATH`` via :func:`shutil.which`, then a ladder of
    common global install dirs (:func:`_cli_fallback_dirs`). This survives the
    host daemon's frozen ``PATH``, which omits nvm/npm/homebrew bin dirs that
    only interactive shell init adds. Returns ``None`` when none resolve; the
    caller decides whether that's fatal.

    :param name: The binary name, e.g. ``"codex"`` or ``"claude"``.
    :param env_var: Optional env var holding an override path/name, e.g.
        ``"OMNIGENT_CODEX_PATH"``.
    :param which: PATH-lookup hook, defaulting to :func:`shutil.which`. The
        native harness resolvers thread their own test seam through here; the
        fallback ladder always uses the real filesystem.
    :returns: An absolute path to the executable, or ``None``.
    """
    which = shutil.which if which is None else which
    if env_var:
        override = os.environ.get(env_var, "").strip()
        if override:
            resolved = which(override)
            if resolved:
                return resolved
            if os.access(override, os.X_OK) and os.path.isfile(override):
                return override
            # A set-but-unresolvable override (typo, moved/non-executable
            # binary) silently falling through to PATH would launch a
            # *different* binary than intended — warn so the misconfig surfaces.
            _logger.warning(
                "%s=%r does not resolve to an executable file; falling back to PATH for %r.",
                env_var,
                override,
                name,
            )
    shim_hit: str | None = None
    on_path = which(name)
    if on_path is not None:
        if not IS_WINDOWS or _is_windows_native_exe(on_path):
            return on_path
        # A batch shim won — see _WINDOWS_NATIVE_EXEC_SUFFIXES for why that is
        # not merely cosmetic. ``shutil.which`` walks PATH directory-major, so
        # a shim in an early directory shadows a native .exe in a later one
        # even though PATHEXT would prefer .EXE *within* a directory: that is
        # exactly the WinGet layout (``...\WinGet\Links\claude.CMD`` ahead of
        # ``~\.local\bin\claude.exe``). Look for the native executable
        # explicitly. PATHEXT resolution can append an extension to a name that
        # already has one and hand back ``claude.exe.cmd``, so vet the result.
        native = which(f"{name}.exe")
        if native is not None and _is_windows_native_exe(native):
            return native
        # Keep the shim as the last resort: on a machine where only a shim
        # exists it is still the CLI, and the caller's own error (the SDK's
        # batch-script refusal, with its install remediation) beats a bare
        # "not found" from here.
        shim_hit = on_path
    for directory in _cli_fallback_dirs():
        for candidate in _cli_candidates(directory, name):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return shim_hit


#: True on native Windows (cmd/PowerShell), i.e. ``os.name == "nt"``. This is
#: *not* true under WSL, where Python reports a Linux platform.
IS_WINDOWS = os.name == "nt"
#: True on any POSIX host (Linux, macOS, BSD, WSL).
IS_POSIX = os.name == "posix"
#: True on Linux specifically (the only platform with bwrap + seccomp).
IS_LINUX = sys.platform.startswith("linux")
#: True on macOS specifically (the seatbelt sandbox platform).
IS_DARWIN = sys.platform == "darwin"

#: True when running inside a PyInstaller-frozen executable, e.g. the
#: packaged Familiar Studio desktop backend (``scripts/desktop_backend_entry.py``
#: -> ``FamiliarStudioBackend.exe``). PyInstaller sets ``sys.frozen = True`` on
#: the bootloader; a normal ``python``/``uv run`` process never has this
#: attribute. Callers that re-invoke ``sys.executable`` as a subprocess (e.g.
#: ``omnigent.cli._start_cli_runner_process``) must branch on this: a frozen
#: ``sys.executable`` is the packaged exe itself, not a real interpreter, so
#: it has no ``-m`` module-execution support and must instead be re-launched
#: through its own entry point's dispatch flags.
IS_PACKAGED_DESKTOP_BACKEND = bool(getattr(sys, "frozen", False))

#: Non-sensitive Windows environment variables that a spawned omnigent
#: subprocess needs to function, for env-passthrough allowlists that otherwise
#: assume POSIX names. Python uppercases env keys on Windows, so these match
#: ``os.environ`` as stored; they are absent on POSIX, so including them in an
#: allowlist is a no-op there (only present vars pass through).
#:
#: - ``SYSTEMROOT`` is MANDATORY: Winsock loads its providers from
#:   ``%SystemRoot%\system32\mswsock.dll``, so a child without it dies at
#:   ``import asyncio`` with ``WinError 10106`` (WSAEPROVIDERFAILEDINIT).
#: - ``USERPROFILE`` / ``HOMEDRIVE`` / ``HOMEPATH`` let ``Path.home()`` /
#:   ``expanduser("~")`` resolve (the Windows analog of POSIX ``HOME``).
#: - ``APPDATA`` / ``LOCALAPPDATA`` are where Windows apps (keyring, pip, npm,
#:   …) keep per-user config and cache.
#: - The rest let a Windows process and shell resolve binaries normally.
#:
#: All are path/identity constants, not credentials — consistent with POSIX
#: ``HOME``/``PATH`` already being allowed.
WINDOWS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
)


def native_terminals_supported() -> bool:
    """Whether this machine can run the tmux-backed native terminal harnesses.

    The native harnesses (``claude-native``, ``codex-native``, …) do not merely
    want a PTY: :mod:`omnigent.inner.terminal` drives a private ``tmux`` server
    for multiplexing, session persistence, scrollback capture and control-mode
    streaming. Windows has no tmux, and ConPTY supplies none of that, so the
    whole family is structurally unavailable there.

    Readiness (:mod:`omnigent.onboarding.harness_readiness`) and the launch
    path (:func:`omnigent.inner.terminal.create_terminal_instance`) both answer
    from here, so the picker cannot offer a harness the launch would refuse —
    which is exactly what it used to do: the readiness check saw the ``claude``
    binary on ``PATH``, reported ``claude-native`` ready, and the session then
    died on the platform refusal with an opaque "Something went wrong".

    :returns: True where a native terminal harness can run at all.
    """
    return not IS_WINDOWS


def default_shell_argv(command: str) -> list[str]:
    """
    Build the argv to run ``command`` through the host's default shell.

    On POSIX this mirrors the long-standing behavior: prefer ``bash`` with
    ``--noprofile --norc`` (skip user rc files for a predictable environment),
    falling back to ``sh -c``. On Windows there is no ``/bin/sh``; route through
    ``cmd.exe`` (``%COMSPEC%``) with ``/c``.

    :param command: The shell command string to execute.
    :returns: An argv list suitable for :func:`subprocess.Popen` (no
        ``shell=True`` needed).
    """
    if IS_WINDOWS:
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", command]
    import shutil

    bash = shutil.which("bash")
    if bash:
        return [bash, "--noprofile", "--norc", "-c", command]
    sh = shutil.which("sh") or "/bin/sh"
    return [sh, "-c", command]


def literal_stdout_shell_command(value: str) -> str:
    """Build a host-shell command that writes *value* exactly to stdout.

    Static provider keys must travel through command-based auth interfaces used
    by several vendor CLIs. POSIX can quote the value for ``printf``. Native
    Windows has no ``printf`` and ``cmd.exe`` quoting is unsafe for arbitrary
    shell metacharacters, so an encoded PowerShell script decodes the UTF-8
    payload and writes it without a trailing newline. PowerShell is addressed
    by a validated absolute ``SystemRoot`` path so a workspace-local executable
    cannot intercept the credential through ``cmd.exe`` search order. Unsafe
    roots that would require shell quoting fail closed; Python's Windows argv
    encoder otherwise turns a leading quoted command into literal backslashes
    before ``cmd.exe`` sees it. The encoding prevents the shell from
    interpreting any character from the value; it is not encryption, so callers
    must still keep the returned command private.

    :param value: Literal text to write, such as a resolved static API key.
    :returns: A command string suitable for :func:`default_shell_argv` or a
        vendor's shell-command credential helper.
    """
    if IS_WINDOWS:
        system_root = os.environ.get("SYSTEMROOT")
        if not system_root:
            raise RuntimeError("SystemRoot is required to resolve trusted Windows PowerShell")
        system_root = ntpath.normpath(system_root)
        drive, tail = ntpath.splitdrive(system_root)
        if (
            len(drive) != 2
            or drive[0] not in string.ascii_letters
            or drive[1] != ":"
            or not tail.startswith("\\")
        ):
            raise RuntimeError("SystemRoot must be an absolute local Windows path")
        safe_tail_characters = frozenset(string.ascii_letters + string.digits + r"\_.-")
        if any(character not in safe_tail_characters for character in tail):
            raise RuntimeError("SystemRoot contains characters unsafe for cmd.exe")
        powershell = ntpath.join(
            system_root,
            "System32",
            "WindowsPowerShell",
            "v1.0",
            "powershell.exe",
        )
        payload = base64.b64encode(value.encode("utf-8")).decode("ascii")
        script = (
            "[Console]::Out.Write([Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{payload}')))"
        )
        encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        arguments = subprocess.list2cmdline(
            [
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded_script,
            ]
        )
        return f"{powershell} {arguments}"
    return f"printf %s {shlex.quote(value)}"


#: Interactive shells we honor from ``$SHELL`` for a user terminal. Anything
#: outside this set (or a ``$SHELL`` that doesn't resolve on PATH) falls back to
#: bash for a predictable pane.
_KNOWN_INTERACTIVE_SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh"})

#: Mainstream interactive shells we proactively offer as launch choices (the
#: "New shell" picker), in display order. The user's ``$SHELL`` is always
#: offered first regardless (see :func:`installed_interactive_shells`); this is
#: the set of well-known alternatives we surface beyond it.
_OFFERED_INTERACTIVE_SHELLS = ("bash", "zsh", "fish")


def default_interactive_shell() -> str:
    """
    Basename of the user's login shell for an interactive terminal.

    Reads ``$SHELL`` and keeps its basename when it names a known shell that
    resolves on PATH; otherwise falls back to ``"bash"``. Returns a basename
    (not the absolute ``$SHELL`` path) so it stays PATH-resolvable when the
    terminal launches under a runner on a different host than the one that read
    the env.

    :returns: A shell basename such as ``"zsh"``, ``"fish"``, or ``"bash"``.
    """
    if IS_WINDOWS:
        # Native tmux/PTY terminals are unsupported on Windows anyway.
        return "bash"
    import shutil

    name = os.path.basename(os.environ.get("SHELL", "")).strip()
    if name in _KNOWN_INTERACTIVE_SHELLS and shutil.which(name):
        return name
    return "bash"


def installed_interactive_shells() -> list[str]:
    """
    Ordered, deduped shell basenames to offer for a new interactive terminal.

    The user's login shell (:func:`default_interactive_shell`) comes first — so
    the "New shell" affordance can treat entry ``[0]`` as the click default —
    followed by any mainstream alternatives (bash/zsh/fish) that resolve on
    PATH. Always non-empty (the default is always present, and bash is the
    ultimate fallback).

    :returns: Basenames such as ``["zsh", "bash", "fish"]`` — the default first.
    """
    ordered = [default_interactive_shell()]
    if IS_WINDOWS:
        # Native tmux/PTY terminals are unsupported on Windows anyway; the lone
        # bash default from above is all we can meaningfully offer.
        return ordered
    import shutil

    for name in _OFFERED_INTERACTIVE_SHELLS:
        if name not in ordered and shutil.which(name):
            ordered.append(name)
    return ordered


def stable_user_id() -> str:
    """
    A stable, filesystem-safe token identifying the current OS user.

    Used to namespace per-user scratch directories (e.g.
    ``omnigent-<id>`` / ``claude-<id>`` under the temp dir). On POSIX this is
    the numeric uid, matching historical behavior. Windows has no ``getuid``;
    derive a short hex digest from the login name so the value is stable across
    runs and safe to embed in a path.

    The digest is for path namespacing only — not security — so ``getuser``'s
    value never needs to be recoverable or collision-proof against an
    adversary; it just needs to be stable and filesystem-safe. SHA-256 with
    ``usedforsecurity=False`` documents that intent (and avoids flagging SHA-1).

    :returns: A short string with no path separators or shell-special chars.
    """
    if IS_POSIX and hasattr(os, "getuid"):
        return str(os.getuid())
    try:
        name = getpass.getuser()
    except (OSError, KeyError, ModuleNotFoundError):
        name = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
    return hashlib.sha256(name.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def resolve_repo_symlink(path: Path) -> Path:
    """
    Follow a Git symlink that a no-symlink Windows checkout left as a text file.

    On Windows with ``core.symlinks=false`` (the default when Developer Mode is
    off and Git was not run elevated), Git materializes a repository symlink as a
    *regular file* whose entire content is the link target — e.g. the checked-out
    ``omnigent/resources/examples/polly`` is a 23-byte file containing
    ``../../../examples/polly`` rather than a link to that directory. Code that
    expects to open the linked directory then reads this stub instead (the
    symptom: ``expected YAML mapping at top level, got str``).

    Detect that exact shape — a small, single-line regular file whose content,
    resolved relative to the stub's parent, names an existing path — and return
    the real target. Everything else (real directories, real symlinks, genuine
    single-file specs, multi-line or unresolvable content) is returned
    unchanged. No-op off Windows, where the symlink is followed natively.

    :param path: The path as resolved from packaged resources.
    :returns: The dereferenced target on Windows when *path* is a Git-symlink
        stub, otherwise *path* unchanged.
    """
    if not IS_WINDOWS:
        return path
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return path
        body = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return path
    target = body.strip()
    if not target or "\n" in target:
        return path
    candidate = path.parent / target
    if candidate.exists():
        return candidate.resolve()
    return path
