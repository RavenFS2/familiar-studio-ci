"""Unit tests for the desktop self-host bootstrap wiring.

Companion to the full real-server regression test in
``tests/server/integration/test_desktop_self_host.py`` — this file checks
the bootstrap's wiring in isolation (no real networking): it resolves the
host identity through the isolated config path, drives
:class:`~omnigent.host.connect.HostProcess` with orphan-reaping disabled,
observes connect/failure transitions through the status holder, retries a
bounded number of times with backoff, and never lets a permanent failure
crash the server.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.identity import HostIdentity
from omnigent.server.desktop_self_host import (
    DesktopSelfHostStatusHolder,
    bootstrap_desktop_self_host,
)

pytestmark = pytest.mark.asyncio


def _speed_up_retries(monkeypatch: pytest.MonkeyPatch, *, max_attempts: int = 3) -> None:
    """Shrink the retry budget/backoff so tests don't burn real wall-clock.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param max_attempts: Value to install for ``_MAX_ATTEMPTS``.
    """
    import omnigent.server.desktop_self_host as module

    monkeypatch.setattr(module, "_MAX_ATTEMPTS", max_attempts)
    monkeypatch.setattr(module, "_RETRY_BASE_S", 0.001)
    monkeypatch.setattr(module, "_RETRY_MAX_INTERVAL_S", 0.001)


async def test_bootstrap_connects_using_the_isolated_config_path_and_disables_reaping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The identity is loaded via ``global_config_path()`` (which honors
    ``OMNIGENT_CONFIG_HOME``) — never the shared ``~/.omnigent/config.yaml``
    a system install or the production daemon reads — and the embedded
    ``HostProcess`` is constructed with orphan-reaping disabled (Required
    1: this runs inside the shared server process, where the reaper's
    process-wide waitid/waitpid could steal an unrelated subprocess's
    exit status).
    """
    config_home = tmp_path / "desktop-config"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    identity = HostIdentity(host_id="a" * 32, name="familiar-studio-desktop")
    seen_paths: list[Path] = []

    def _fake_load_or_create(path: Path) -> HostIdentity:
        seen_paths.append(path)
        return identity

    calls: dict[str, Any] = {}

    class _FakeHostProcess:
        def __init__(
            self,
            got_identity: HostIdentity,
            got_url: str,
            *,
            enable_orphan_reaping: bool = True,
            on_connected: Any = None,
        ) -> None:
            calls["identity"] = got_identity
            calls["url"] = got_url
            calls["enable_orphan_reaping"] = enable_orphan_reaping
            calls["on_connected"] = on_connected

        async def run(self) -> None:
            calls["ran"] = True
            if calls["on_connected"] is not None:
                calls["on_connected"]()
            raise RuntimeError("stop — test only needs one attempt")

    import omnigent.host.connect as connect_module
    import omnigent.host.identity as identity_module

    monkeypatch.setattr(identity_module, "load_or_create_host_identity", _fake_load_or_create)
    monkeypatch.setattr(connect_module, "HostProcess", _FakeHostProcess)
    _speed_up_retries(monkeypatch, max_attempts=1)

    status = DesktopSelfHostStatusHolder()
    await bootstrap_desktop_self_host("http://127.0.0.1:16767", status)

    assert seen_paths == [config_home / "config.yaml"]
    assert calls["identity"] == identity
    assert calls["url"] == "http://127.0.0.1:16767"
    assert calls["enable_orphan_reaping"] is False
    assert calls["ran"] is True
    # on_connected fired before the (test-injected) failure, so the
    # holder's LAST word is still the subsequent failure — this test only
    # confirms the hook was wired through and invoked without raising.


async def test_on_connected_flips_status_online_without_resetting_the_failure_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Required 5 / observability: a successful connect is visible on the
    status holder without polling ``GET /v1/hosts``.

    Regression guard for a real infinite-loop bug caught by this exact
    test during review: an earlier version reset the failure-attempt
    counter to 0 inside ``on_connected``. A ``HostProcess.run()`` call
    that connects and then fails again in short order (unrealistic here,
    but the outer supervisor must not assume otherwise) reset the
    counter just before each failure incremented it back to 1 — so the
    give-up threshold could never be reached: a full-speed, unbounded
    retry loop (confirmed running hundreds of thousands of iterations in
    seconds before this fix). ``attempts`` is now a monotonic failure
    count for the bootstrap's whole lifetime, unaffected by interim
    successful connects — see ``_mark_online``'s comment.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "desktop-config"))
    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        lambda path: HostIdentity(host_id="d" * 32, name="doesnt-matter"),
    )
    _speed_up_retries(monkeypatch, max_attempts=5)

    attempt_count = {"n": 0}

    class _OnlineThenFailsForever:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._on_connected = kwargs["on_connected"]

        async def run(self) -> None:
            attempt_count["n"] += 1
            self._on_connected()  # simulate a successful handshake
            raise RuntimeError(f"drop #{attempt_count['n']}")

    import omnigent.host.connect as connect_module

    monkeypatch.setattr(connect_module, "HostProcess", _OnlineThenFailsForever)

    status = DesktopSelfHostStatusHolder()
    # This must complete promptly (not hang/spin) — the regression this
    # test guards is exactly an unbounded loop here.
    await asyncio.wait_for(
        bootstrap_desktop_self_host("http://127.0.0.1:16767", status), timeout=5.0
    )

    # Every attempt connected (on_connected fired) before failing again;
    # the bootstrap still gives up after exactly _MAX_ATTEMPTS TOTAL
    # failures despite every one of them being preceded by a successful
    # connect — proving on_connected does not disrupt the failure budget.
    assert attempt_count["n"] == 5
    assert status.current.status == "failed"
    assert status.current.attempts == 5


async def test_identity_load_failure_is_retried_not_left_to_crash_the_lifespan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Required 2 regression guard: a failure loading/creating the host
    identity — which happens BEFORE ``HostProcess.run()`` is ever called —
    must be caught by the same retry loop as a connection failure, not
    escape uncaught. The ASGI lifespan's shutdown only catches
    ``CancelledError`` around this task (see ``omnigent/server/app.py``),
    so anything else escaping here would break the server's shutdown
    contract.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "desktop-config"))
    _speed_up_retries(monkeypatch, max_attempts=3)

    def _always_fails(path: Path) -> HostIdentity:
        raise OSError("disk full")

    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity", _always_fails
    )

    status = DesktopSelfHostStatusHolder()
    # Must not raise — this is the exact contract Required 2 flags as broken.
    await bootstrap_desktop_self_host("http://127.0.0.1:16767", status)

    assert status.current.status == "failed"
    assert status.current.attempts == 3
    assert "disk full" in (status.current.detail or "")


async def test_bootstrap_gives_up_after_exhausting_the_retry_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Required 4: a permanent failure is retried a BOUNDED number of
    times with backoff (not zero, not forever) and then surfaces as an
    explicit ``"failed"`` status instead of vanishing into logs only.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "desktop-config"))
    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        lambda path: HostIdentity(host_id="b" * 32, name="doesnt-matter"),
    )
    _speed_up_retries(monkeypatch, max_attempts=4)

    run_calls = {"n": 0}

    class _AlwaysFailingHostProcess:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def run(self) -> None:
            run_calls["n"] += 1
            raise RuntimeError("simulated permanent failure")

    import omnigent.host.connect as connect_module

    monkeypatch.setattr(connect_module, "HostProcess", _AlwaysFailingHostProcess)

    status = DesktopSelfHostStatusHolder()
    # Must not raise.
    await bootstrap_desktop_self_host("http://127.0.0.1:16767", status)

    assert run_calls["n"] == 4
    assert status.current.status == "failed"
    assert status.current.attempts == 4
    assert "simulated permanent failure" in (status.current.detail or "")


async def test_bootstrap_propagates_cancellation_when_run_lets_it_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancellation (server shutdown) is NOT retried like other failures.

    Baseline case: a ``HostProcess.run()`` that lets ``CancelledError``
    propagate naturally (does not catch it) — cancelling this task must
    still raise :class:`asyncio.CancelledError` out of it, so the
    lifespan's ``task.cancel()`` + ``await task`` observes it and
    shutdown doesn't hang waiting on a task that silently ate its own
    cancellation. See the companion test below for the REAL
    ``HostProcess.run()``'s actual (trickier) behavior.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "desktop-config"))
    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        lambda path: HostIdentity(host_id="c" * 32, name="doesnt-matter"),
    )

    class _NeverEndingHostProcess:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def run(self) -> None:
            await asyncio.Event().wait()  # runs "forever" until cancelled

    import omnigent.host.connect as connect_module

    monkeypatch.setattr(connect_module, "HostProcess", _NeverEndingHostProcess)

    status = DesktopSelfHostStatusHolder()
    task = asyncio.create_task(bootstrap_desktop_self_host("http://127.0.0.1:16767", status))
    await asyncio.sleep(0)  # let it start and block on the Event
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_bootstrap_propagates_cancellation_even_when_run_swallows_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression guard for a real deadlock caught during review.

    The REAL :meth:`~omnigent.host.connect.HostProcess.run` deliberately
    CATCHES ``asyncio.CancelledError`` internally (its own top-level
    ``except (KeyboardInterrupt, asyncio.CancelledError): break`` /
    ``pass`` — correct for its CLI Ctrl-C UX) and returns ``None``
    normally instead of re-raising. Confirmed live with a real server: a
    naive supervisor that assumed cancellation "always propagates" saw
    ``run()`` return normally, treated that as an ordinary failure, and
    kept retrying — so the ASGI lifespan's ``task.cancel()`` + ``await
    task`` on shutdown hung indefinitely, since nothing ever again
    raised ``CancelledError`` out of this coroutine.

    This fake reproduces that swallowing behavior; the fix is
    ``Task.cancelling()`` — verified here.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "desktop-config"))
    monkeypatch.setattr(
        "omnigent.host.identity.load_or_create_host_identity",
        lambda path: HostIdentity(host_id="e" * 32, name="doesnt-matter"),
    )

    class _SwallowsCancellationLikeTheRealHostProcess:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def run(self) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # exactly what the real HostProcess.run() does
            # Falls through and returns None normally — no re-raise.

    import omnigent.host.connect as connect_module

    monkeypatch.setattr(connect_module, "HostProcess", _SwallowsCancellationLikeTheRealHostProcess)

    status = DesktopSelfHostStatusHolder()
    task = asyncio.create_task(bootstrap_desktop_self_host("http://127.0.0.1:16767", status))
    await asyncio.sleep(0)  # let it start and block on the Event
    task.cancel()
    # Bound the wait without cancelling `task` a second time (it's already
    # cancelling) — the regression this test guards is exactly an
    # indefinite hang here.
    done, pending = await asyncio.wait([task], timeout=2.0)
    assert task in done, "task did not finish within 2s — hang reproduced"
    assert not pending
    assert task.cancelled()
