"""Single point for re-invoking this program as a Python module subprocess.

Root cause this module exists to remove
=======================================

Omnigent spawns helper processes by re-invoking its own interpreter::

    [sys.executable, "-P", "-m", "<some.module>", *args]

That is correct under a real interpreter and **fatally wrong** inside the
packaged Familiar Studio desktop backend, where ``sys.executable`` is the
PyInstaller-frozen ``FamiliarStudioBackend`` executable. A frozen
executable is not an interpreter: it has no ``-m`` module execution and no
``-P``. It hands its whole literal argv to
``scripts/desktop_backend_entry.py``, whose mandatory launch-token gate
then fails with the signature crash::

    ValueError: '--familiar-launch-token-file' is not in list
    RuntimeError: --familiar-launch-token-file is required

This failure was fixed three times, once per call site, by copy-pasting an
``if IS_PACKAGED_DESKTOP_BACKEND:`` branch into that site (PR #29 for
``omnigent.cli._start_cli_runner_process``, PR #30/#31 for
``omnigent.host.connect.HostProcess._spawn_runner_proc``). Each fix was
correct and each left every *other* re-invocation site broken — the packaged
app still crashed, because the site that actually failed in the field was
:meth:`omnigent.runtime.harnesses.process_manager.HarnessProcessManager._spawn_harness_process`
spawning ``omnigent.runtime.harnesses._runner``, and the host daemon spawn in
``omnigent.cli`` was broken the same way.

So the root cause is not any one call site. It is that *"re-invoke myself
running module X"* had no single implementation to be correct in. This
module is that implementation. Call :func:`module_spawn_argv` instead of
building ``[sys.executable, "-m", ...]`` by hand, and the packaged case is
handled once, for every caller, forever.

``tests/test_packaged_entry.py`` enforces this: it scans the source tree for
new hand-rolled ``sys.executable`` + ``-m`` spawns and fails on any that does
not route through here.

The packaged handshake
======================

Under the frozen build the argv becomes::

    [sys.executable,
     "--familiar-launch-token-file", "<path>",
     "--familiar-module-entry", "<some.module>",
     *args]

``scripts/desktop_backend_entry.py`` consumes and unlinks the token file
before any heavy import, verifies the token, then dispatches to the named
module's ``main()``. The module name is checked against
:data:`PACKAGED_ENTRY_MODULES` on both sides, so the entry point can only
ever be steered into a known Omnigent entry point.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeAlias

from omnigent._platform import IS_PACKAGED_DESKTOP_BACKEND, IS_WINDOWS

# Literals duplicated in scripts/desktop_backend_entry.py, which cannot import
# this module: it lives outside the omnigent package and must run its token gate
# before any omnigent import. tests/test_packaged_entry.py asserts both copies
# stay in sync.
LAUNCH_TOKEN_FILE_ARG = "--familiar-launch-token-file"
MODULE_ENTRY_ARG = "--familiar-module-entry"

#: Legacy single-purpose spelling of ``MODULE_ENTRY_ARG`` for
#: ``omnigent.runner._entry``, introduced by PR #29 before the generic
#: dispatch existed. Nothing emits it any more — :func:`module_spawn_argv`
#: always emits ``MODULE_ENTRY_ARG`` — but the entry point still accepts it.
RUNNER_ENTRY_ARG = "--familiar-runner-entry"

#: Modules the packaged entry point may be dispatched into. An allowlist
#: rather than "import whatever argv names": the entry point is the packaged
#: app's only executable surface, and a bounded set of known entry points is
#: the property worth keeping, independent of who can influence argv.
PACKAGED_ENTRY_MODULES = frozenset(
    {
        "omnigent.cli",
        "omnigent.host._daemon_entry",
        "omnigent.inner.os_env",
        "omnigent.runner._entry",
        "omnigent.runtime.harnesses._runner",
        "omnigent.tools._runner",
    }
)


#: A spawned child handle this module only ever ``wait()``s on. Both stream
#: modes appear at call sites — the harness and runner spawns are binary, the
#: os_env helper is ``text=True`` — and the reaper is indifferent to which.
_SpawnedProcess: TypeAlias = "subprocess.Popen[bytes] | subprocess.Popen[str]"


class LaunchTokenProtectionError(RuntimeError):
    """A launch-token file could not be protected, so no spawn was attempted.

    Raised before any process is created: the token file is deleted and the
    caller must treat this as a clean "could not start", never as a runner
    that may or may not be alive.
    """


def _current_windows_user_sid() -> str:
    """Return the SID of the user represented by this process token.

    The process token is the authority Windows actually uses for access
    checks.  Reading ``TokenUser`` avoids trusting mutable environment
    variables and yields an identity that stays stable across account renames,
    localized account names, and domain/local name collisions.

    :returns: Canonical string SID, e.g. ``"S-1-5-21-..."``.
    :raises OSError: If the process token or its user SID cannot be queried.
    """
    import ctypes
    from ctypes import wintypes

    token_query = 0x0008
    token_user = 1
    error_insufficient_buffer = 122

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("user", SidAndAttributes)]

    # These attributes exist only on Windows, while Pyrefly runs on every CI
    # platform. Resolve them dynamically after the caller's IS_WINDOWS gate.
    windows_ctypes: Any = ctypes
    win_dll = windows_ctypes.WinDLL
    get_last_error = windows_ctypes.get_last_error
    win_error = windows_ctypes.WinError
    kernel32 = win_dll("kernel32", use_last_error=True)
    advapi32 = win_dll("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    token_handle = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(token_handle)
    ):
        raise win_error(get_last_error())
    try:
        required = wintypes.DWORD()
        if advapi32.GetTokenInformation(token_handle, token_user, None, 0, ctypes.byref(required)):
            raise OSError("GetTokenInformation unexpectedly accepted an empty buffer")
        if get_last_error() != error_insufficient_buffer or required.value == 0:
            raise win_error(get_last_error())

        buffer = ctypes.create_string_buffer(required.value)
        if not advapi32.GetTokenInformation(
            token_handle,
            token_user,
            buffer,
            required,
            ctypes.byref(required),
        ):
            raise win_error(get_last_error())
        sid = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents.user.sid
        sid_string = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(sid_string)):
            raise win_error(get_last_error())
        try:
            value = ctypes.wstring_at(sid_string)
            if not value:
                raise OSError("ConvertSidToStringSidW returned an empty SID")
            return value
        finally:
            kernel32.LocalFree(sid_string)
    finally:
        kernel32.CloseHandle(token_handle)


def harden_launch_token_file(token_path: Path) -> None:
    """Restrict a just-written launch-token file to the current user.

    Mirrors ``web/electron/src/packaged_backend.js``'s ``hardenTokenFile``
    for the main backend's own token file: POSIX permissions are already
    owner-only from :func:`write_launch_token_file`'s ``chmod``, but that
    has no effect on Windows — NTFS security descriptors are a separate
    mechanism POSIX mode bits do not map onto, so the file would otherwise
    keep whatever (potentially broader) ACL it inherits from its parent temp
    directory. On Windows this resets the ACL to grant only the current user
    full control by its SID. Fail-closed: raises if the identity cannot be
    resolved or the ACL reset cannot be verified to have applied, so the caller
    aborts the spawn instead of shipping a token file some other local account
    could read.

    :param token_path: Path to the just-written token file.
    :raises LaunchTokenProtectionError: If the process-token SID could not be
        resolved or Windows ACL hardening failed.
    """
    if not IS_WINDOWS:
        return
    try:
        user_sid = _current_windows_user_sid()
        subprocess.run(
            ["icacls.exe", str(token_path), "/inheritance:r", "/grant:r", f"*{user_sid}:F"],
            check=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        raise LaunchTokenProtectionError(
            f"could not protect the runner launch token file: {exc}"
        ) from exc


def write_launch_token_file() -> Path:
    """Write a fresh one-time launch token file for a packaged spawn.

    The file holds a 64-character hex token plus this process's PID
    (``"<token>:<pid>"``), written to an owner-only-readable temp file and
    further ACL-hardened on Windows (see :func:`harden_launch_token_file`).
    The entry point reads and unlinks it before importing the rest of the
    server stack; its ``_consume_launch_token`` both length/hex-validates the
    token and checks the PID against its own ``os.getppid()`` — binding the
    token to the process that generated it, so a file left over from a
    crashed prior spawn (this process now dead) cannot be replayed by an
    unrelated later spawn.

    :returns: Path to the written token file.
    :raises LaunchTokenProtectionError: If Windows ACL hardening fails (the
        token file is deleted before this propagates — no spawn is attempted).
    """
    fd, raw_path = tempfile.mkstemp(prefix="familiar-runner-launch-", suffix=".token")
    token_path = Path(raw_path)
    # Everything from here on — writing the payload, narrowing POSIX
    # permissions, Windows ACL hardening — is one cleanup-guarded unit: any
    # failure at any step must delete the token file rather than leaving a
    # partially-prepared one behind, since no spawn will happen to consume it.
    try:
        try:
            payload = f"{secrets.token_hex(32)}:{os.getpid()}"
            os.write(fd, payload.encode("ascii"))
        finally:
            os.close(fd)
        token_path.chmod(0o600)
        harden_launch_token_file(token_path)
    except BaseException:
        token_path.unlink(missing_ok=True)
        raise
    return token_path


def module_spawn_argv(
    module: str,
    module_args: Sequence[str] = (),
    *,
    isolate_cwd: bool = True,
) -> tuple[list[str], Path | None]:
    """Build the argv that re-invokes this program running ``module``'s ``main()``.

    **This is the one function every "spawn myself as a module" call site must
    use.** Hand-rolling ``[sys.executable, "-m", module]`` is what broke the
    packaged desktop backend three times; see the module docstring.

    Under a real interpreter this returns the ordinary ``-P -m`` command and
    no token file. Under the packaged desktop backend
    (:data:`~omnigent._platform.IS_PACKAGED_DESKTOP_BACKEND`) it mints a
    one-time launch token file and returns the frozen entry point's dispatch
    argv instead.

    The caller owns the returned token file: on a spawn failure it must
    unlink it, and after a successful spawn it must arrange removal — pass
    the process handle to :func:`start_token_reaper` (``subprocess.Popen``)
    or :func:`reap_token_file_async` (``asyncio`` process).

    :param module: Dotted module path to run, e.g.
        ``"omnigent.runtime.harnesses._runner"``. Must be in
        :data:`PACKAGED_ENTRY_MODULES`.
    :param module_args: Arguments passed through to the module's ``main()``.
    :param isolate_cwd: Pass ``-P`` so the inherited cwd stays off the child's
        ``sys.path`` (the default: a checkout you launched from must not shadow
        the installed omnigent). Set ``False`` only for a child that is
        expected to import from its working directory. Ignored under the
        packaged build, which has no ``sys.path`` to inherit from a checkout.
    :returns: ``(argv, token_path)``; ``token_path`` is ``None`` when not
        packaged.
    :raises ValueError: If ``module`` is not an allowlisted entry point.
    :raises LaunchTokenProtectionError: If the token file could not be
        protected. Nothing has spawned; treat as a clean "could not start".
    """
    if module not in PACKAGED_ENTRY_MODULES:
        raise ValueError(
            f"{module!r} is not an allowlisted packaged entry module; "
            f"add it to PACKAGED_ENTRY_MODULES (and to the copy in "
            f"scripts/desktop_backend_entry.py) if it is a real entry point"
        )
    if not IS_PACKAGED_DESKTOP_BACKEND:
        # -P keeps the inherited cwd off sys.path so a checkout you launched
        # from cannot shadow the installed omnigent the child imports.
        isolation = ["-P"] if isolate_cwd else []
        return ([sys.executable, *isolation, "-m", module, *module_args], None)
    token_path = write_launch_token_file()
    argv = [
        sys.executable,
        LAUNCH_TOKEN_FILE_ARG,
        str(token_path),
        MODULE_ENTRY_ARG,
        module,
        *module_args,
    ]
    return (argv, token_path)


def _reap_token_file(proc: _SpawnedProcess, token_path: Path) -> None:
    """Delete a launch-token file once the spawned process exits.

    Run as the target of a daemon thread, started right after a successful
    spawn. A single ``poll()`` immediately after ``Popen()`` returns cannot
    reliably tell "the child is about to consume the token file in a moment"
    apart from "the child is about to crash" — both look identical (still
    alive, not yet exited) at that instant. If the child later dies without
    anything polling it again, a token file it never reached would otherwise
    leak on disk indefinitely.

    Blocking on ``proc.wait()`` instead removes that race entirely: this only
    proceeds to unlink once the OS has confirmed the process actually exited
    — whether that's because it crashed before ever reaching
    ``_consume_launch_token()`` (the file is still there — the case that
    needed fixing), or because it ran a full, healthy session and only exited
    much later (the file was already unlinked by the child itself within its
    first moments of execution, so the unlink below is a harmless, idempotent
    no-op).

    ``Popen.wait()`` is documented safe to call concurrently from multiple
    threads, so an independent ``wait()`` on the same handle elsewhere is
    fine — both block until the OS confirms exit and read the same cached
    ``returncode``.

    :param proc: The spawned process handle.
    :param token_path: Path to the launch-token file to guarantee gets removed.
    :returns: None.
    """
    proc.wait()
    token_path.unlink(missing_ok=True)


def start_token_reaper(proc: _SpawnedProcess, token_path: Path | None) -> None:
    """Guarantee ``token_path`` is removed once ``proc`` exits.

    A no-op when ``token_path`` is ``None`` (the not-packaged case). Failure
    to start the reaper thread is deliberately swallowed: a child process is
    ALREADY RUNNING at this point, and tearing a healthy spawn down over a
    leftover short-lived, owner-only temp file would be the worse outcome.

    :param proc: The spawned process handle.
    :param token_path: Token file to remove, or ``None``.
    :returns: None.
    """
    if token_path is None:
        return
    # Thread.start() can fail (e.g. a RuntimeError at the OS thread limit).
    # Best-effort by design: the child process is ALREADY RUNNING, and tearing
    # a healthy spawn down over a leftover short-lived, owner-only temp file
    # would be the worse outcome. The child normally unlinks the file itself as
    # its very first action, so this only leaks if the child ALSO crashes early.
    with contextlib.suppress(BaseException):
        threading.Thread(
            target=_reap_token_file,
            args=(proc, token_path),
            daemon=True,
            name="familiar-runner-token-reaper",
        ).start()


async def reap_token_file_async(proc: object, token_path: Path | None) -> None:
    """``asyncio`` counterpart of :func:`start_token_reaper`.

    :meth:`asyncio.subprocess.Process.wait` is a coroutine, so the thread
    reaper cannot be reused for the harness spawn path. Await the child, then
    unlink. Intended to be run as a detached task; exceptions are contained so
    a failed reap can never surface as a spawn failure.

    :param proc: The spawned process handle (anything with an awaitable
        ``wait()``).
    :param token_path: Token file to remove, or ``None``.
    :returns: None.
    """
    if token_path is None:
        return
    try:
        # Contained on purpose, cancellation included: this runs as a detached
        # task, so a failed or cancelled wait must still reach the unlink below
        # and must never surface as a spawn failure.
        with contextlib.suppress(BaseException):
            await proc.wait()  # type: ignore[attr-defined]
    finally:
        token_path.unlink(missing_ok=True)
