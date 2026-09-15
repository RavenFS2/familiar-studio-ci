"""Platform gate for native (tmux/PTY) terminal harnesses.

``harness_readiness`` already reports every tmux-backed harness as
``unsupported-platform`` on Windows, but the launch and ensure funnels used to
try anyway: the provider adapter booted real processes first (``opencode
serve``, the Codex app-server) and only then failed deep inside
``create_terminal_instance`` — once per retry, with a traceback from each of
the three layers that logged it.

These tests pin ``native_terminals_supported`` in both directions so the
refusal is asserted on any host OS: it must happen at the point of creation,
after the existence check, and without running the adapter.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.runner.native.orchestration import (
    NativeLaunchContext,
    NativeTerminalsUnsupportedError,
)

_UNSUPPORTED = "omnigent.runner.native.orchestration.native_terminals_supported"


class _FakeTerminalRegistry:
    """Terminal registry stub for the launch shell (bool existence check)."""

    def __init__(self, existing: bool = False) -> None:
        self._existing = existing

    def get(self, session_id: str, terminal_name: str, session_key: str) -> object | None:
        return object() if self._existing else None

    async def cleanup_conversation(self, session_id: str) -> None:
        self._existing = False


class _FakeLaunchRegistry:
    def __init__(self, terminal_registry: _FakeTerminalRegistry) -> None:
        self.terminal_registry = terminal_registry


class _FakeEnsureRegistry:
    """Resource registry stub for the ensure shell (view-based existence check)."""

    terminal_registry = None

    def __init__(self, existing: SessionResourceView | None = None) -> None:
        self._existing = existing
        self.closed: list[tuple[str, str]] = []

    async def get_terminal_resource(
        self, session_id: str, terminal_id: str
    ) -> SessionResourceView | None:
        return self._existing

    async def close_terminal(self, session_id: str, terminal_id: str) -> bool:
        self.closed.append((session_id, terminal_id))
        return True


def _launch_ctx(
    events: list[tuple[str, dict[str, Any]]],
    *,
    existing: bool = False,
    session_id: str = "conv_gate",
) -> NativeLaunchContext:
    """Build a launch context that records every published event."""
    return NativeLaunchContext(
        session_id=session_id,
        resource_registry=_FakeLaunchRegistry(_FakeTerminalRegistry(existing)),  # type: ignore[arg-type]
        publish_event=lambda name, event: events.append((name, event)),
    )


def _ensure_ctx(registry: _FakeEnsureRegistry) -> NativeLaunchContext:
    """Build a launch context whose registry drives the ensure shell."""
    return NativeLaunchContext(
        session_id="conv_gate",
        resource_registry=registry,  # type: ignore[arg-type]
        publish_event=lambda _name, _event: None,
    )


@pytest.mark.asyncio
async def test_launch_refuses_before_the_adapter_when_the_platform_has_no_tmux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No native terminal on this platform => the adapter never runs.

    The adapter is where the side effects live, so "did it run" is the
    assertion that matters: a refusal after the boot would still leave an
    ``opencode serve`` process (or a Codex app-server) behind.
    """
    from omnigent.runner.native import _launch_native_terminal

    async def _must_not_call(ctx: NativeLaunchContext) -> object:
        raise AssertionError("adapter must not run without a native terminal")

    monkeypatch.setattr(_UNSUPPORTED, lambda: False)
    monkeypatch.setattr("omnigent.runner.native._launch_pi", _must_not_call)
    events: list[tuple[str, dict[str, Any]]] = []

    result = await _launch_native_terminal("pi-native", _launch_ctx(events), ensure_locks={})

    assert result is False
    # One session.status: failed carrying the actionable reason, and no
    # terminal_pending pair — nothing was ever pending.
    assert [name for name, _ in events] == ["conv_gate"]
    (_session, event) = events[0]
    assert event["type"] == "session.status"
    assert event["status"] == "failed"
    message = event["error"]["message"]
    assert "Pi" in message
    assert "not supported on this platform" in message
    assert "SDK-based harness" in message
    # A platform fact has no log to point the reader at.
    assert "runner log" not in message


@pytest.mark.asyncio
async def test_launch_still_creates_when_the_platform_has_a_native_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate is not over-broad: a supported platform still reaches the adapter."""
    from omnigent.runner.native import _launch_native_terminal

    called: list[str] = []

    async def _fake_launch_pi(ctx: NativeLaunchContext) -> object:
        called.append(ctx.session_id)
        return object()

    monkeypatch.setattr(_UNSUPPORTED, lambda: True)
    monkeypatch.setattr("omnigent.runner.native._launch_pi", _fake_launch_pi)

    result = await _launch_native_terminal("pi-native", _launch_ctx([]), ensure_locks={})

    assert result is True
    assert called == ["conv_gate"]


@pytest.mark.asyncio
async def test_launch_returns_an_existing_terminal_even_without_platform_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered terminal wins over the platform verdict.

    The gate sits at the point of creation, not at the top of the funnel: a
    session that already owns a terminal (a transfer in, a registry seeded by
    another path) must keep it rather than be told its platform cannot host
    one.
    """
    from omnigent.runner.native import _launch_native_terminal

    async def _must_not_call(ctx: NativeLaunchContext) -> object:
        raise AssertionError("adapter must not run when a terminal already exists")

    monkeypatch.setattr(_UNSUPPORTED, lambda: False)
    monkeypatch.setattr("omnigent.runner.native._launch_pi", _must_not_call)
    events: list[tuple[str, dict[str, Any]]] = []

    result = await _launch_native_terminal(
        "pi-native", _launch_ctx(events, existing=True), ensure_locks={}
    )

    assert result is True
    assert events == []


@pytest.mark.asyncio
async def test_launch_reraises_for_the_turn_path_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``reraise=True`` (the turn-path cold boot) gets the exception, not an event.

    That caller turns the failure into its own HTTP response, so publishing
    here as well would render the same failure twice.
    """
    from omnigent.runner.native import _launch_native_terminal

    async def _must_not_call(ctx: NativeLaunchContext) -> object:
        raise AssertionError("adapter must not run without a native terminal")

    monkeypatch.setattr(_UNSUPPORTED, lambda: False)
    monkeypatch.setattr("omnigent.runner.native._launch_opencode", _must_not_call)
    events: list[tuple[str, dict[str, Any]]] = []

    with pytest.raises(NativeTerminalsUnsupportedError) as excinfo:
        await _launch_native_terminal(
            "opencode-native", _launch_ctx(events), ensure_locks={}, reraise=True
        )

    assert "OpenCode" in str(excinfo.value)
    assert events == []


@pytest.mark.asyncio
async def test_ensure_refuses_before_the_adapter_when_the_platform_has_no_tmux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ensure (attach / reattach) funnel refuses at the same point."""
    from omnigent.runner.native import _ensure_native_terminal

    async def _must_not_call(ctx: NativeLaunchContext) -> object:
        raise AssertionError("adapter must not run without a native terminal")

    monkeypatch.setattr(_UNSUPPORTED, lambda: False)
    monkeypatch.setattr("omnigent.runner.native._launch_goose", _must_not_call)

    resp = await _ensure_native_terminal(
        "goose", _ensure_ctx(_FakeEnsureRegistry(existing=None)), ensure_locks={}
    )

    assert resp is not None and resp.status_code == 500
    body = json.loads(bytes(resp.body))
    assert body["error"]["code"] == "native_terminal_start_failed"
    assert "Goose" in body["error"]["message"]
    assert "not supported on this platform" in body["error"]["message"]


@pytest.mark.asyncio
async def test_ensure_returns_an_existing_terminal_even_without_platform_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An existing terminal is still returned as-is, not refused."""
    from omnigent.runner.native import _ensure_native_terminal

    async def _must_not_call(ctx: NativeLaunchContext) -> object:
        raise AssertionError("adapter must not run when a terminal already exists")

    monkeypatch.setattr(_UNSUPPORTED, lambda: False)
    monkeypatch.setattr("omnigent.runner.native._launch_goose", _must_not_call)
    existing = SessionResourceView(
        id="terminal_goose_main", type="terminal", session_id="conv_gate", name="existing"
    )

    resp = await _ensure_native_terminal(
        "goose", _ensure_ctx(_FakeEnsureRegistry(existing=existing)), ensure_locks={}
    )

    assert resp is not None and resp.status_code == 200
    assert json.loads(bytes(resp.body))["name"] == "existing"
