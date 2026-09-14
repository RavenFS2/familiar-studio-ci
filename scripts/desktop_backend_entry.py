"""Entry point for the self-contained Familiar Studio desktop backend."""

import os
import re
import sys
from pathlib import Path

TOKEN_FILE_ARG = "--familiar-launch-token-file"

# Strict: exactly 64 hex-digit characters, nothing else. bytes.fromhex()
# alone is NOT sufficient — it silently skips internal ASCII whitespace
# between byte pairs (documented stdlib behavior), so e.g. a 64-character
# string with 62 hex digits and 2 embedded spaces passes a bare
# len(token) == 64 check yet decodes to only 31 bytes. A regex fullmatch
# against hex digits only rejects that (and any other non-hex character)
# outright, independent of the decoder's own leniency.
_HEX_TOKEN_PATTERN = re.compile(r"[0-9a-fA-F]{64}")

# Dispatch flags for an Omnigent helper process re-invoking this frozen
# executable. This executable is NOT a Python interpreter: it has no "-m"
# module execution, so the ``sys.executable -P -m <module>`` command used
# outside the packaged app just hands that literal argv to
# ``_consume_launch_token()`` and fails with "'--familiar-launch-token-file'
# is not in list". ``MODULE_ENTRY_ARG`` is how a spawn site reaches a module's
# ``main()`` through this entry point instead: the token gate below still
# applies uniformly, but dispatch skips click's ``cli()`` and calls the named
# module's ``main()`` directly.
#
# Keep these literals and ``ENTRY_MODULES`` in sync with
# ``omnigent/_packaged_entry.py``, which cannot be imported here (it lives
# inside the omnigent package, and the token gate must run before any omnigent
# import). ``tests/test_packaged_entry.py`` asserts both copies match.
MODULE_ENTRY_ARG = "--familiar-module-entry"

# Legacy single-purpose spelling of MODULE_ENTRY_ARG for the runner, from
# before the generic dispatch existed. Nothing emits it any more; still
# accepted so an older spawn site cannot silently regress into the crash above.
RUNNER_ENTRY_ARG = "--familiar-runner-entry"

# Modules this entry point may be dispatched into. An allowlist rather than
# "import whatever argv names": this executable is the packaged app's only
# executable surface, and a bounded set of known entry points is the property
# worth keeping, independent of who can influence argv.
ENTRY_MODULES = frozenset(
    {
        "omnigent.cli",
        "omnigent.host._daemon_entry",
        "omnigent.inner.os_env",
        "omnigent.runner._entry",
        "omnigent.runtime.harnesses._runner",
        "omnigent.tools._runner",
    }
)


def _consume_launch_token() -> str:
    """Read and unlink the one-use credential before importing the server stack.

    The file's required shape depends on which dispatch path the
    module-entry flags select (checked here, before those flags are
    stripped from ``sys.argv`` later in ``__main__`` — this function runs
    first) — the two formats are mutually exclusive, not just
    differently validated:

    * Module dispatch (``MODULE_ENTRY_ARG`` or the legacy
      ``RUNNER_ENTRY_ARG`` present): MUST be
      ``"<64-hex-token>:<parent-pid>"``, written by
      ``omnigent._packaged_entry.write_launch_token_file``. A bare token
      (no ``:pid`` suffix) is rejected outright — it would otherwise
      have nothing to check, silently accepting any token with the right
      shape regardless of who wrote it. The PID binds the token to the
      direct parent process that wrote it: a token file left over from a
      crashed prior spawn embeds that spawn's now-dead parent PID, which
      will not match ``os.getppid()`` for a new, unrelated spawn, so it
      cannot be replayed. (Residual risk, accepted as proportionate: OS
      PID reuse could in principle make an unrelated new process match a
      stale embedded PID: the file is short-lived — this process's very
      first line unlinks it — owner-only-readable, ACL-hardened on
      Windows, and the token itself is an unguessable 256-bit value, so
      this alone is not treated as exploitable.)
    * Main-backend dispatch (neither flag present): MUST be a bare
      64-hex-character token, written by
      ``web/electron/src/packaged_backend.js`` (unchanged since PR
      #25/#28). A ``:pid``-suffixed value is rejected here too, so the
      two formats can never be confused for one another.

    Either way the token portion must match ``_HEX_TOKEN_PATTERN``
    exactly — see its comment for why ``bytes.fromhex()`` alone is not a
    strict enough check.
    """
    try:
        index = sys.argv.index(TOKEN_FILE_ARG)
        token_path = Path(sys.argv[index + 1])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"{TOKEN_FILE_ARG} is required") from exc
    del sys.argv[index : index + 2]
    is_module_dispatch = MODULE_ENTRY_ARG in sys.argv or RUNNER_ENTRY_ARG in sys.argv
    try:
        raw = token_path.read_text(encoding="ascii").strip()
    finally:
        token_path.unlink(missing_ok=True)

    launch_token, sep, bound_pid = raw.partition(":")
    if _HEX_TOKEN_PATTERN.fullmatch(launch_token) is None:
        raise RuntimeError("Invalid Familiar Studio launch token")
    if is_module_dispatch:
        if not sep:
            raise RuntimeError("Invalid Familiar Studio launch token")
        try:
            bound_pid_matches = int(bound_pid) == os.getppid()
        except ValueError as exc:
            raise RuntimeError("Invalid Familiar Studio launch token") from exc
        if not bound_pid_matches:
            raise RuntimeError("Invalid Familiar Studio launch token")
    elif sep:
        raise RuntimeError("Invalid Familiar Studio launch token")
    return launch_token


_EARLY_LAUNCH_TOKEN = _consume_launch_token() if __name__ == "__main__" else None

# Keep every non-bootstrap import below token consumption. PyInstaller's
# FastAPI/SQLAlchemy/Omnigent imports are substantial, and the credential must
# not remain on disk while they execute.
import hashlib  # noqa: E402
import hmac  # noqa: E402

from fastapi.responses import Response  # noqa: E402

import omnigent.server.app as server_app  # noqa: E402
from omnigent.cli import cli  # noqa: E402


def _proof(launch_token: str, role: str, challenge: str) -> str:
    return hmac.new(
        bytes.fromhex(launch_token),
        f"{role}:{challenge}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _install_desktop_identity(launch_token: str) -> None:
    """Install identity using the credential consumed before server imports."""

    original_create_app = server_app.create_app

    def create_app(*args, **kwargs):
        app = original_create_app(*args, **kwargs)

        @app.middleware("http")
        async def desktop_identity(request, call_next):
            if request.url.path == "/__familiar_studio/identity":
                challenge = request.headers.get("x-familiar-studio-challenge", "")
                supplied = request.headers.get("x-familiar-studio-proof", "")
                expected = _proof(launch_token, "client", challenge)
                if not hmac.compare_digest(supplied, expected):
                    return Response(status_code=403)
                return Response(
                    status_code=204,
                    headers={"x-familiar-studio-proof": _proof(launch_token, "server", challenge)},
                )
            return await call_next(request)

        return app

    server_app.create_app = create_app


def _enable_desktop_self_host() -> None:
    """Inject ``--desktop-self-host`` into ``sys.argv`` for the ``server`` command.

    This entry point is the ONLY way the packaged self-contained backend
    starts, and it has no system-installed CLI or separate host daemon to
    register "this machine" as a host — see
    ``omnigent/server/desktop_self_host.py`` for the full root-cause
    writeup. ``server``'s ``--desktop-self-host`` flag opts into that
    bootstrap.

    Deliberately an explicit CLI argument injected here, NOT an env var:
    an env var (the original implementation) can leak into the ordinary
    production daemon's environment — inherited shell env, CI, a
    misconfigured launcher — and silently activate desktop-only behavior
    on a real multi-tenant server. A flag can only reach ``server`` if
    something explicitly put it on THIS process's command line, and only
    this function ever does that.

    A no-op when ``"server"`` is not present in ``sys.argv`` (defensive:
    this entry point is only ever launched with that subcommand today,
    but a future subcommand should not get a flag it doesn't define).

    :returns: None.
    """
    if "server" in sys.argv:
        sys.argv.append("--desktop-self-host")


def _dispatch_module_entry() -> None:
    """Run the ``main()`` of the module named by ``MODULE_ENTRY_ARG``.

    Strips the dispatch flag and the module name from ``sys.argv`` so the
    target module sees exactly the arguments the spawn site passed after
    them, byte for byte what it would have received from
    ``python -m <module> <args...>``.

    :raises SystemExit: If the requested module is not allowlisted.
    :returns: None.
    """
    if RUNNER_ENTRY_ARG in sys.argv:
        # Legacy spelling: implies omnigent.runner._entry, carries no module
        # name of its own.
        sys.argv.remove(RUNNER_ENTRY_ARG)
        module = "omnigent.runner._entry"
    else:
        index = sys.argv.index(MODULE_ENTRY_ARG)
        try:
            module = sys.argv[index + 1]
        except IndexError:
            raise SystemExit(f"{MODULE_ENTRY_ARG} requires a module name") from None
        del sys.argv[index : index + 2]
    if module not in ENTRY_MODULES:
        raise SystemExit(f"{module!r} is not a permitted Familiar Studio entry module")

    if module == "omnigent.cli":
        # The CLI's entry point is the click group itself, not a main().
        from omnigent.cli import cli as _module_main
    else:
        # importlib rather than a static import: the module is chosen at
        # runtime from ENTRY_MODULES. PyInstaller cannot follow that, so every
        # allowlisted module is force-included via --collect-all omnigent
        # (see web/electron/build/buildBackend.js).
        import importlib

        _module_main = importlib.import_module(module).main

    _module_main()


if __name__ == "__main__":
    assert _EARLY_LAUNCH_TOKEN is not None
    if MODULE_ENTRY_ARG in sys.argv or RUNNER_ENTRY_ARG in sys.argv:
        # These helper processes never serve /__familiar_studio/identity and
        # never call server_app.create_app(), so they need neither
        # _install_desktop_identity() nor the server/--desktop-self-host
        # dispatch — just the token gate above (already satisfied) and the
        # target module's own main().
        _dispatch_module_entry()
    else:
        _install_desktop_identity(_EARLY_LAUNCH_TOKEN)
        _enable_desktop_self_host()
        cli()
