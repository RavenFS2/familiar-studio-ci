"""Regression coverage: fresh-DB first-launch desktop self-host bootstrap.

Reproduces the packaged Familiar Studio desktop backend's "No hosts" bug
(see ``omnigent/server/desktop_self_host.py`` for the full root-cause
writeup): PR #14/#15 gave the packaged app its own isolated per-install
SQLite DB, but nothing ever connected a host to it, so the web UI's host
picker was permanently empty and session/project creation was blocked
from the very first launch.

This boots a REAL server — a real bound loopback socket, a real
``uvicorn.Server`` — against a brand-new, empty SQLite DB with
``desktop_self_host_url`` set exactly the way ``omnigent.cli``'s
``server`` command sets it for ``--desktop-self-host``, and proves a host
shows up ``online`` in ``GET /v1/hosts`` with no external CLI, terminal,
or second process involved — only the fix under test.

Readiness is asserted via the bootstrap's own explicit
``GET /v1/desktop/self-host-status`` signal (``"connecting"`` /
``"online"`` / ``"failed"`` — see ``omnigent/server/desktop_self_host.py``)
rather than polling ``GET /v1/hosts`` and guessing whether an absence
means "still connecting" or "gave up": the host tunnel's own capability
probe can legitimately take up to ``_HOST_CAPABILITY_INIT_TIMEOUT_S``
(15s, in ``omnigent/host/connect.py``) before the handshake even starts,
so a poll racing a short, guessed deadline is exactly the kind of
flakiness this endpoint exists to eliminate.
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn

from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore

pytestmark = pytest.mark.asyncio

_POLL_INTERVAL_S = 0.2
# Generous relative to the host tunnel's own worst-case pre-handshake
# budget (a 15s capability probe — _HOST_CAPABILITY_INIT_TIMEOUT_S in
# omnigent/host/connect.py — plus connect/hello round trip), with wide
# margin for a loaded CI/dev box. Bootstrap readiness is asserted via the
# explicit status endpoint, not a guessed deadline against DB eventual
# consistency, so this budget only needs to be generous, not exact.
_SELF_HOST_READY_TIMEOUT_S = 45.0
# Once the bootstrap's own status flips to "online", the server-side DB
# upsert (triggered by the same hello frame) trails by at most a network
# round trip — this is a short settle window, not a guess about the
# whole handshake.
_HOSTS_API_SETTLE_TIMEOUT_S = 5.0


def _bind_free_loopback_socket() -> socket.socket:
    """Bind (and listen on) a free loopback TCP port, without releasing it.

    Handing the still-open socket straight to ``uvicorn.Server.serve()``
    (rather than closing it and re-binding by number) avoids the
    bind-race a close/reopen round trip would risk — nothing else can
    steal the port in between because it's never released.

    :returns: A bound, listening socket on ``127.0.0.1:<free port>``.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(100)
    return sock


async def test_fresh_db_first_launch_bootstraps_one_online_host(
    tmp_path: Path,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A brand-new install's DB starts with zero hosts; the desktop
    self-host bootstrap alone connects one — exactly what the packaged
    app depends on for a usable first launch.
    """
    # Isolate the host identity file the same way the packaged app does
    # (packaged_backend.js sets OMNIGENT_CONFIG_HOME to the app's own data
    # dir) — proves the bootstrap never reads or writes the shared
    # ~/.omnigent/config.yaml a system install (or the production daemon)
    # uses.
    desktop_config_home = tmp_path / "desktop-config"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(desktop_config_home))

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    host_store = HostStore(db_uri)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
    )

    # Confirm the fresh DB really starts with zero hosts — the exact bug
    # symptom ("No hosts" in the picker) before the fix.
    assert host_store.list_hosts("local") == []

    sock = _bind_free_loopback_socket()
    port = sock.getsockname()[1]
    self_url = f"http://127.0.0.1:{port}"

    # Mirrors omnigent.cli's `server` command: it computes
    # desktop_self_host_url from its own --port and passes it into
    # create_app before uvicorn ever binds.
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        host_store=host_store,
        desktop_self_host_url=self_url,
    )

    # timeout_graceful_shutdown: uvicorn defaults this to None (wait
    # indefinitely for in-flight connections/tasks before force-cancelling —
    # see uvicorn.Server.shutdown()'s documented order: close listening
    # sockets, THEN wait up to this timeout for tasks to finish naturally,
    # THEN force-cancel, and ONLY THEN run the ASGI lifespan shutdown handler
    # that cancels the desktop_self_host_task). The self-connected host
    # tunnel this test brings up is a deliberately long-lived connection
    # that never closes on its own, so leaving this at its default hangs
    # shutdown indefinitely — confirmed live during review (a bare
    # `asyncio.wait_for(serve_task, timeout=10.0)` never fired: wait_for
    # cancels-then-reawaits the inner future, so it inherits whatever the
    # inner uvicorn shutdown sequence actually takes). Bounded here exactly
    # like production's real posture — `omnigent.cli`'s `server` command
    # passes the identical `_SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S` (default
    # 5s) — so this test's shutdown behaves like the real desktop backend,
    # not an unbounded wait unique to how the test builds the server.
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=5
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with httpx.AsyncClient(base_url=self_url, timeout=5.0) as client:
            last_status: dict[str, object] = {}
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _SELF_HOST_READY_TIMEOUT_S
            while loop.time() < deadline:
                if serve_task.done():
                    # A crashed server never becomes healthy; surface its
                    # exception now instead of spinning out the poll budget.
                    serve_task.result()
                try:
                    resp = await client.get("/v1/desktop/self-host-status")
                except httpx.HTTPError:
                    await asyncio.sleep(_POLL_INTERVAL_S)
                    continue
                if resp.status_code == 200:
                    last_status = resp.json()
                    if last_status["status"] == "online":
                        break
                    if last_status["status"] == "failed":
                        pytest.fail(
                            f"desktop self-host bootstrap gave up: {last_status!r}"
                        )
                await asyncio.sleep(_POLL_INTERVAL_S)
            else:
                pytest.fail(
                    f"desktop self-host bootstrap never reached 'online' within "
                    f"{_SELF_HOST_READY_TIMEOUT_S}s (last status: {last_status!r})"
                )

            # The bootstrap's own status is now authoritatively "online" — the
            # server-side DB upsert triggered by the same hello frame trails
            # by at most a network round trip, so this settle window is short
            # and deterministic, not a re-guess of the whole handshake.
            hosts: list[dict[str, object]] = []
            settle_deadline = loop.time() + _HOSTS_API_SETTLE_TIMEOUT_S
            while loop.time() < settle_deadline:
                resp = await client.get("/v1/hosts")
                if resp.status_code == 200:
                    hosts = resp.json()["hosts"]
                    if any(h["status"] == "online" for h in hosts):
                        break
                await asyncio.sleep(_POLL_INTERVAL_S)
            else:
                pytest.fail(
                    f"bootstrap status was 'online' but GET /v1/hosts never "
                    f"agreed within {_HOSTS_API_SETTLE_TIMEOUT_S}s "
                    f"(last GET /v1/hosts: {hosts!r})"
                )
    finally:
        server.should_exit = True
        # Generous margin over the 5s timeout_graceful_shutdown above (its
        # own force-cancel step, then the lifespan shutdown that cancels
        # desktop_self_host_task, both need a moment to actually unwind).
        await asyncio.wait_for(serve_task, timeout=20.0)

    online = [h for h in hosts if h["status"] == "online"]
    assert len(online) == 1, f"expected exactly one online host, got {hosts!r}"
    assert online[0]["owner"] == "local"

    # The identity that made this work was persisted under the isolated
    # desktop config dir, never the shared ~/.omnigent/config.yaml a
    # system install (or the production daemon) uses.
    assert (desktop_config_home / "config.yaml").exists()
