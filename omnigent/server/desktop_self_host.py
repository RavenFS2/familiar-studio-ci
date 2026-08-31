"""Automatic "this machine" host bootstrap for the self-contained desktop backend.

Root cause this module fixes
-----------------------------
A "host" only exists once a live ``omnigent host`` process (a
:class:`~omnigent.host.connect.HostProcess`) dials the server's
``/v1/hosts/{host_id}/tunnel`` WebSocket and registers itself
(``omnigent/server/routes/host_tunnel.py``). There is no DB seed step
that manufactures a host row — the always-on production daemon at
``~/.local/share/uv/tools/omnigent`` (port 6767) only ever *looks*
pre-populated because a user (or its installer) ran ``omnigent start`` /
``omnigent host`` against it at some point in its long-lived history,
and that registration persists in its long-lived DB across restarts.

The packaged Familiar Studio desktop app (``scripts/desktop_backend_entry.py``,
wired by ``web/electron/src/packaged_backend.js``) spawns its own
self-contained backend on an isolated port with a brand-new per-install
SQLite DB (PR #14/#15) — so it starts with zero host rows, and nothing
ever connects one:

* The Electron "Run on this machine" affordance
  (``web/electron/src/main.js`` ``omnigent:host-control`` /
  ``server_manager.ensureHostConnected``) shells out to a
  *system-installed* ``omnigent`` CLI resolved via ``PATH`` — exactly the
  dependency the self-contained backend was built to not require. On a
  machine with only the packaged app installed, that resolution comes
  back empty, so the button never renders
  (``web/src/lib/nativeBridge.ts`` ``HostIdentity.cliInstalled``).
* The fallback copy in the web UI ("Connect one from your terminal") is
  unactionable for the same reason — there is no separate CLI install to
  run a terminal command with.

So the host picker is permanently empty and session/project creation is
blocked from the very first launch, with no manual recovery available
from inside the app.

The fix
-------
The packaged backend's own executable already bundles the full
``omnigent`` package (``scripts/desktop_backend_entry.py`` imports and
runs ``omnigent.cli.cli``), including the host-daemon machinery
(:mod:`omnigent.host.connect`). Rather than spawning a second OS process
to reuse it — which would need the packaged entry point's mandatory
launch-token handshake reworked for a non-``server`` subcommand — this
module runs :class:`~omnigent.host.connect.HostProcess` as a background
asyncio task *inside the same server process*, dialing back into its own
loopback port. The server ends up as a host of itself, with no
dependency on a system-installed CLI, a terminal, or a second process.

Wired from ``omnigent/cli.py``'s ``server`` command via the explicit
``--desktop-self-host`` CLI flag (injected into ``sys.argv`` only by
``scripts/desktop_backend_entry.py`` — deliberately not an env var, so
an ambient environment leak into the ordinary production daemon can
never activate it there) into
:func:`omnigent.server.app.create_app`'s ``desktop_self_host_url``
parameter, and started from the FastAPI lifespan
(``omnigent/server/app.py``) after uvicorn has bound its port.

Embedded-process hazards this module works around
---------------------------------------------------
Running :class:`~omnigent.host.connect.HostProcess` inside the full
server process — rather than its own dedicated OS process, as every
other ``omnigent host`` invocation does — creates two hazards specific
to this embedding, both handled here:

* **Orphan-reaper cross-talk.** ``HostProcess.run()`` normally installs a
  process-wide child subreaper and periodically reaps any of ITS
  process's reapable children via ``os.waitid(P_ALL, ...)`` /
  ``os.waitpid(-1, ...)`` — safe when the host owns a dedicated process
  whose only children are its own runners. Inside the shared server
  process, those calls can reap ANY of the server's own unrelated
  subprocesses (sandbox/git tooling, etc.) before that code's own
  ``Popen.wait()`` does, silently corrupting its exit status to 0. Fixed
  by passing ``enable_orphan_reaping=False``.
* **Startup/shutdown never crashes the server.** Nothing here may ever
  propagate an exception into the ASGI lifespan — see
  :func:`bootstrap_desktop_self_host`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

_logger = logging.getLogger(__name__)

# Bounded retry budget for an attempt that fails before ever reaching a
# live tunnel — a host-identity load/config error (Path.mkdir/open
# failing: disk full, a permissions hiccup, an antivirus lock on
# Windows), or HostProcess.run() itself raising (it only does so on a
# genuinely PERMANENT condition — see its own docstring — after
# exhausting its OWN internal reconnect budget for transient failures;
# this outer retry is a second, coarser safety net for the rest, most
# usefully the identity/config load that happens before run() is even
# called). Exponential backoff capped at _RETRY_MAX_INTERVAL_S; after
# _MAX_ATTEMPTS consecutive failures the loop gives up for good and
# settles into "failed" — bounded, so a permanently broken config
# doesn't spin the desktop app forever, but generous enough (the worst
# case is a few minutes of wall clock) to ride out a slow first-boot
# filesystem hiccup.
_RETRY_BASE_S = 2.0
_RETRY_MAX_INTERVAL_S = 60.0
_MAX_ATTEMPTS = 8


@dataclasses.dataclass(frozen=True)
class DesktopSelfHostStatus:
    """Point-in-time snapshot of the desktop self-host bootstrap.

    Exposed (read-only) via ``GET /v1/desktop/self-host-status`` so the
    desktop UI — and tests — can observe bootstrap progress directly
    instead of polling ``GET /v1/hosts`` and guessing whether an absence
    means "still connecting" or "gave up".

    :param status: ``"connecting"`` (attempting the first connect, or
        waiting to retry after a failure), ``"online"`` (the tunnel has
        completed at least one successful handshake — see
        :func:`bootstrap_desktop_self_host`), or ``"failed"`` (the retry
        budget is exhausted; permanently degraded until the app
        restarts).
    :param detail: Human-readable cause of the most recent failure, or
        ``None`` before any failure has happened.
    :param attempts: Consecutive failed attempts since the last
        successful connect (0 while connecting for the first time, or
        once online).
    """

    status: str
    detail: str | None = None
    attempts: int = 0


class DesktopSelfHostStatusHolder:
    """Mutable holder for the current :class:`DesktopSelfHostStatus`.

    Every update replaces :attr:`current` wholesale with a new frozen
    dataclass instance — fields are never mutated in place — so a
    concurrent reader (the status HTTP route) always observes a fully
    formed, internally consistent snapshot. Safe without a lock: both
    the writer (:func:`bootstrap_desktop_self_host`) and readers run on
    the single-threaded asyncio event loop, where a plain attribute
    assignment can never be observed half-written.
    """

    def __init__(self) -> None:
        self.current = DesktopSelfHostStatus(status="connecting")


async def bootstrap_desktop_self_host(
    self_url: str,
    status: DesktopSelfHostStatusHolder,
) -> None:
    """Connect this machine to *self_url* as its own host, with bounded retry.

    Loads (or creates, on first launch) a host identity scoped to this
    install's isolated config dir (:func:`omnigent.config.global_config_path`,
    which honors ``OMNIGENT_CONFIG_HOME`` — never the shared
    ``~/.omnigent/config.yaml`` a system install uses), then runs
    :meth:`~omnigent.host.connect.HostProcess.run` against *self_url*
    with orphan-reaping disabled (see the module docstring) and an
    ``on_connected`` hook that flips *status* to ``"online"``.

    Both the identity load and the ``run()`` call are inside the retry
    loop's ``try`` — an identity-load failure (e.g. a transient
    filesystem error creating ``config.yaml``) is retried exactly like a
    connection failure, not left to escape uncaught into the ASGI
    lifespan (which only catches ``CancelledError`` around this task —
    see ``omnigent/server/app.py``).

    ``HostProcess.run()`` either raises — on a permanent failure (auth /
    authorization / outdated server, or a loopback server that kept
    refusing connections for good) after it has already exhausted its
    OWN internal reconnect budget for transient failures — or returns
    ``None`` normally, which it ALSO does when cancelled: run() itself
    catches ``asyncio.CancelledError`` internally (for its CLI Ctrl-C
    UX) and never re-raises it. This function detects that specific
    case via ``Task.cancelling()`` (see the inline comment where
    ``run()`` is awaited) and re-synthesizes the swallowed
    ``CancelledError`` so it still propagates out of this function
    uninterrupted, letting the lifespan's ``task.cancel()`` + ``await
    task`` observe it and shut down cleanly — without this, a
    cancelled bootstrap task would never actually exit, and shutdown
    would hang waiting on it forever. Every OTHER failure (including a
    genuine "run() returned normally" on a NOT-cancelled task, which
    would mean run()'s contract changed) is retried up to
    :data:`_MAX_ATTEMPTS` times with exponential backoff, then logged
    and swallowed — a host-bootstrap failure can never take the server
    down; worst case the picker stays empty (now observably so, via
    *status*) until the app is restarted.

    :param self_url: This server's own loopback base URL, e.g.
        ``"http://127.0.0.1:16767"``.
    :param status: Holder updated with each attempt's outcome.
    :returns: Never, under normal operation — runs until cancelled.
    """
    from omnigent.config import global_config_path
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import load_or_create_host_identity

    attempts = 0

    def _mark_online() -> None:
        # Deliberately does NOT reset `attempts`: a HostProcess.run() call
        # that connects and then fails again in short order (its OWN
        # internal reconnect loop absorbs ordinary transient blips —
        # reaching here at all means IT already gave up) would otherwise
        # reset the counter just before each failure increments it back
        # to 1, so `giving_up` could never become true — an unbounded,
        # full-speed retry loop. `attempts` is a monotonic count of
        # failures across this bootstrap's whole lifetime instead: simple
        # and provably bounded. By the time a single `run()` call raises
        # at all, it has already exhausted its own generous internal
        # budget, so accumulating _MAX_ATTEMPTS such raises over the
        # server's lifetime before giving up for good is already a
        # last-resort, not a routine reconnect.
        status.current = DesktopSelfHostStatus(status="online")

    while True:
        try:
            identity = load_or_create_host_identity(global_config_path())
            _logger.info(
                "desktop self-host: connecting %r (%s) to %s",
                identity.name,
                identity.host_id,
                self_url,
            )
            await HostProcess(
                identity,
                self_url,
                enable_orphan_reaping=False,
                on_connected=_mark_online,
            ).run()
            # HostProcess.run() deliberately CATCHES asyncio.CancelledError
            # (and KeyboardInterrupt) internally and returns normally — see
            # its own top-level ``except (KeyboardInterrupt,
            # asyncio.CancelledError): break`` / ``pass`` clauses. That is
            # correct for its designed CLI use (Ctrl-C should exit
            # ``omnigent host`` cleanly, no traceback) but means a
            # cancellation delivered to THIS task while it's inside
            # run() — exactly what the ASGI lifespan's
            # ``desktop_self_host_task.cancel()`` does on shutdown — never
            # propagates out of the ``await`` above: run() just returns
            # `None`` like any other clean exit. Left unhandled, this
            # task would treat that as "run() returned without raising"
            # (the RuntimeError further down) and keep retrying forever,
            # so the lifespan's ``await desktop_self_host_task`` would
            # hang indefinitely — confirmed live during review (verified
            # with a real server + real cancellation: the task never
            # exited).
            #
            # Task.cancelling() is the standard fix for exactly this
            # shape: cancel() increments a per-task pending-cancellation
            # counter that only decrements via a matching uncancel() —
            # which run() never calls — so it stays > 0 here even though
            # the CancelledError itself was swallowed several frames
            # down. Re-synthesizing it lets the normal
            # ``except asyncio.CancelledError: raise`` below do its job.
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling() > 0:
                raise asyncio.CancelledError()
            # run() only returns by raising (a permanent failure) or by
            # swallowing a cancellation (handled above) — reaching here
            # on a task that was NOT cancelled would mean that contract
            # changed underneath us. Treat it as a failure rather than
            # silently exiting the loop into an unreported dead task.
            raise RuntimeError(
                "HostProcess.run() returned without raising or being cancelled"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts += 1
            detail = f"{type(exc).__name__}: {exc}"
            giving_up = attempts >= _MAX_ATTEMPTS
            status.current = DesktopSelfHostStatus(
                status="failed" if giving_up else "connecting",
                detail=detail,
                attempts=attempts,
            )
            if giving_up:
                _logger.exception(
                    "desktop self-host: giving up on %s after %d attempts — "
                    "the host picker will show no hosts until the app is "
                    "restarted",
                    self_url,
                    attempts,
                )
                return
            wait_s = min(_RETRY_BASE_S * (2 ** (attempts - 1)), _RETRY_MAX_INTERVAL_S)
            _logger.warning(
                "desktop self-host: attempt %d/%d for %s failed (%s) — "
                "retrying in %.0fs",
                attempts,
                _MAX_ATTEMPTS,
                self_url,
                detail,
                wait_s,
            )
            await asyncio.sleep(wait_s)
