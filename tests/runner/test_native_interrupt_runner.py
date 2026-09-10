"""Unit tests for ``NativeInterruptRunner`` (PR 1.6 interrupt/stop seam).

These drive the runner class directly with lightweight fakes, complementing the
HTTP-path tests in ``test_app_sessions_native_events_lifecycle.py`` /
``test_app_sessions_native_supervision.py`` (which POST to ``/events`` and patch
the bridge-module control functions). The focus here is the registry dispatch
and the descriptor-collapsed uniform handlers: which harnesses route where, the
no-handler fall-through contract (antigravity/opencode), and the 503 mapping.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.responses import Response

from omnigent.runner.native.interrupt import NativeInterruptRunner

# ---------------------------------------------------------------------------
# antigravity-native Stop/interrupt dispatch (FS-STABILITY-03)
#
# Prior to this, antigravity-native had no handler here at all — ``interrupt``
# / ``stop`` returned ``None`` for it (see ``test_no_handler_harnesses_return_none``
# above) and the caller fell through to the in-process turn cancel, which is
# gated on the runner's ``_active_turns`` and therefore does not reach agy at
# all (the write path returns as soon as a turn is typed into the TUI). These
# drive the new dedicated dispatch with a fake ``AntigravityNativeExecutor`` so
# the wiring (bridge-dir resolution, 503 mapping, elicitation resolution, parent
# wake) is exercised without a live agy.
# ---------------------------------------------------------------------------


@dataclass
class _FakeAck:
    """Stand-in for ``_SubagentDeliveryAck``."""

    delivered: bool = True
    entry: object | None = None
    reason: str = "delivered"


class _FakeTerminalRegistry:
    def __init__(self) -> None:
        self.closed: list[str] = []

    def list_for_conversation(self, conv_id: str) -> list[Any]:
        return []


class _FakeResourceRegistry:
    def __init__(self) -> None:
        self.terminal_registry = _FakeTerminalRegistry()

    async def close_terminal(self, conv_id: str, terminal_id: str) -> bool:
        return True


def _make_runner(**overrides: Any) -> tuple[NativeInterruptRunner, dict[str, Any]]:
    """Build a runner with recording fakes; return it plus a capture dict."""
    captured: dict[str, Any] = {"published": [], "wakes": []}

    def _publish(conv_id: str, event: dict[str, Any]) -> None:
        captured["published"].append((conv_id, event))

    def _mark_and_wake(child_session_id: str, *, status: str, output: str | None) -> _FakeAck:
        captured["wakes"].append((child_session_id, status, output))
        return _FakeAck()

    async def _codex_bridge_state(conv_id: str, *, action: str, **_kw: Any) -> Any | None:
        return None

    def _client_safe(exc: BaseException, *, context: str) -> str:
        return f"safe:{context}"

    kwargs: dict[str, Any] = {
        "server_client": SimpleNamespace(),
        "resource_registry": _FakeResourceRegistry(),
        "publish_event": _publish,
        "mark_subagent_terminal_and_wake": _mark_and_wake,
        "session_sub_agent_names": {},
        "codex_bridge_state_for_session": _codex_bridge_state,
        "client_safe_error_detail": _client_safe,
        "logger": logging.getLogger("test.interrupt"),
    }
    kwargs.update(overrides)
    return NativeInterruptRunner(**kwargs), captured


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["opencode-native", "claude-sdk", None])
async def test_no_handler_harnesses_return_none(harness: str | None) -> None:
    """Harnesses without an interrupt/stop handler return None (caller falls through).

    ``antigravity-native`` used to be in this list — it fell through to the
    in-process turn cancel (gated on the runner's ``_active_turns``, which the
    antigravity write path rarely populates). FS-STABILITY-03 gives it a
    dedicated handler (see the antigravity-native dispatch tests below), so it
    no longer belongs here.
    """
    runner, _ = _make_runner()
    assert await runner.interrupt(harness, "conv_x") is None
    assert await runner.stop(harness, "conv_x") is None


@pytest.mark.asyncio
async def test_uniform_interrupt_injects_and_wakes_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uniform interrupt calls the bridge inject fn and wakes the parent."""
    import omnigent.goose_native_bridge as goose_bridge

    calls: list[Any] = []

    def _inject(bridge_dir: Any, *, timeout_s: float) -> None:
        calls.append((bridge_dir, timeout_s))

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", _inject)

    runner, captured = _make_runner()
    resp = await runner.interrupt("goose-native", "conv_g")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert calls == [("dir/conv_g", 1.0)]
    assert captured["wakes"] == [("conv_g", "cancelled", "[System: sub-agent interrupted]")]


@pytest.mark.asyncio
async def test_pi_interrupt_uses_enqueue_without_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pi's uniform interrupt uses enqueue_interrupt with no timeout kwarg."""
    import omnigent.pi_native_bridge as pi_bridge

    calls: list[Any] = []
    monkeypatch.setattr(pi_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(
        pi_bridge, "enqueue_interrupt", lambda bridge_dir: calls.append(bridge_dir)
    )

    runner, _ = _make_runner()
    resp = await runner.interrupt("pi-native", "conv_p")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert calls == ["dir/conv_p"]


@pytest.mark.asyncio
async def test_uniform_interrupt_bridge_error_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RuntimeError from the bridge inject maps to a 503 with the error code."""
    import json

    import omnigent.qwen_native_bridge as qwen_bridge

    def _boom(bridge_dir: Any, *, timeout_s: float) -> None:
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(qwen_bridge, "bridge_dir_for_session_id", lambda conv: "d")
    monkeypatch.setattr(qwen_bridge, "inject_interrupt", _boom)

    runner, captured = _make_runner()
    resp = await runner.interrupt("qwen-native", "conv_q")

    assert resp is not None and resp.status_code == 503
    body = json.loads(bytes(resp.body))
    assert body["error"] == "qwen_native_interrupt_failed"
    assert body["detail"] == "safe:qwen-native interrupt"
    # No parent wake on failure.
    assert captured["wakes"] == []


@pytest.mark.asyncio
async def test_uniform_stop_kills_tears_down_and_goes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uniform stop kills the bridge, publishes idle, and wakes the parent."""
    import omnigent.cursor_native_bridge as cursor_bridge

    killed: list[Any] = []
    monkeypatch.setattr(cursor_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(
        cursor_bridge,
        "kill_session",
        lambda bridge_dir, *, timeout_s: killed.append((bridge_dir, timeout_s)),
    )

    runner, captured = _make_runner()
    resp = await runner.stop("cursor-native", "conv_c")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert killed == [("dir/conv_c", 1.0)]
    idle = [e for _, e in captured["published"] if e.get("status") == "idle"]
    assert idle == [{"type": "session.status", "status": "idle"}]
    assert captured["wakes"] == [("conv_c", "cancelled", "[System: sub-agent stopped]")]


@pytest.mark.asyncio
async def test_uniform_stop_kill_failure_returns_503_without_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed kill returns 503 and does NOT publish idle (no lie to the UI)."""
    import json

    import omnigent.hermes_native_bridge as hermes_bridge

    def _boom(bridge_dir: Any, *, timeout_s: float) -> None:
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(hermes_bridge, "bridge_dir_for_session_id", lambda conv: "d")
    monkeypatch.setattr(hermes_bridge, "kill_session", _boom)

    runner, captured = _make_runner()
    resp = await runner.stop("hermes-native", "conv_h")

    assert resp is not None and resp.status_code == 503
    assert json.loads(bytes(resp.body))["error"] == "hermes_native_stop_failed"
    assert [e for _, e in captured["published"] if e.get("status") == "idle"] == []


@pytest.mark.asyncio
async def test_codex_and_pi_stop_route_to_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex/pi have no distinct stop — stop() routes to their interrupt handler."""
    import omnigent.pi_native_bridge as pi_bridge

    calls: list[str] = []
    monkeypatch.setattr(pi_bridge, "bridge_dir_for_session_id", lambda conv: conv)
    monkeypatch.setattr(
        pi_bridge, "enqueue_interrupt", lambda bridge_dir: calls.append(bridge_dir)
    )

    runner, _ = _make_runner()
    resp = await runner.stop("pi-native", "conv_p")

    assert isinstance(resp, Response) and resp.status_code == 204
    # The interrupt path ran (enqueue_interrupt), not a kill_session.
    assert calls == ["conv_p"]


@pytest.mark.asyncio
async def test_codex_interrupt_noop_when_no_bridge_state() -> None:
    """codex interrupt returns 204 when there is no live bridge state."""
    runner, _ = _make_runner()  # default codex_bridge_state returns None
    resp = await runner.interrupt("codex-native", "conv_cx")
    assert isinstance(resp, Response) and resp.status_code == 204


@pytest.mark.asyncio
async def test_claude_stop_is_idempotent_without_advertised_tmux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-absent Claude pane still completes stop teardown."""
    import omnigent.claude_native_bridge as claude_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
        del server_client, session_id
        return "bridge123"

    def _absent(bridge_dir: Any, *, timeout_s: float) -> None:
        del bridge_dir, timeout_s
        raise claude_bridge.TmuxSessionNotAdvertised("not advertised")

    monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bridge_id: bridge_id)
    monkeypatch.setattr(claude_bridge, "kill_session", _absent)

    runner, captured = _make_runner()
    resp = await runner.stop("claude-native", "conv_cn")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert captured["wakes"] == [("conv_cn", "cancelled", "[System: sub-agent stopped]")]


@pytest.mark.asyncio
async def test_claude_interrupt_resolves_bridge_id_and_injects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude interrupt resolves the bridge id, injects, and wakes the parent."""
    import omnigent.claude_native_bridge as claude_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
        return f"bid-{session_id}"

    injected: list[Any] = []
    monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bid: f"dir/{bid}")
    monkeypatch.setattr(
        claude_bridge,
        "inject_interrupt",
        lambda bridge_dir, *, timeout_s: injected.append((bridge_dir, timeout_s)),
    )

    runner, captured = _make_runner()
    resp = await runner.interrupt("claude-native", "conv_cl")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert injected == [("dir/bid-conv_cl", 1.0)]
    assert captured["wakes"] == [("conv_cl", "cancelled", "[System: sub-agent interrupted]")]


# ---------------------------------------------------------------------------
# antigravity-native dispatch tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeStopOutcome:
    """Stand-in for ``AntigravityStopOutcome``."""

    ok: bool
    reason: str = ""
    elicitation_id: str | None = None


class _FakeAntigravityExecutor:
    """Records construction args and returns a canned ``stop_cascade`` outcome."""

    #: Set by each test before the runner call; class-level so the lazily
    #: constructed instance (created inside interrupt.py) can read it.
    outcome: _FakeStopOutcome = _FakeStopOutcome(ok=True)
    #: Captured constructor calls: list of (bridge_dir, request_session_id).
    constructed: list[tuple[Any, str | None]] = []
    #: Captured stop_cascade call args.
    stop_calls: list[str] = []

    def __init__(self, bridge_dir: Any = None, *, request_session_id: str | None = None) -> None:
        type(self).constructed.append((bridge_dir, request_session_id))

    async def stop_cascade(self, session_key: str) -> _FakeStopOutcome:
        type(self).stop_calls.append(session_key)
        return type(self).outcome


def _install_fake_antigravity_executor(
    monkeypatch: pytest.MonkeyPatch, *, outcome: _FakeStopOutcome
) -> _FakeAntigravityExecutor:
    """Patch the lazily-imported executor class and bridge-dir resolution."""
    import omnigent.antigravity_native_bridge as antigravity_bridge
    import omnigent.inner.antigravity_native_executor as antigravity_executor_mod

    fake_cls = _FakeAntigravityExecutor
    fake_cls.outcome = outcome
    fake_cls.constructed = []
    fake_cls.stop_calls = []
    monkeypatch.setattr(antigravity_executor_mod, "AntigravityNativeExecutor", fake_cls)
    monkeypatch.setattr(
        antigravity_bridge, "bridge_dir_for_bridge_id", lambda bridge_id: f"dir/{bridge_id}"
    )
    return fake_cls


def _make_antigravity_runner(
    monkeypatch: pytest.MonkeyPatch, *, labels: dict[str, str] | None = None
) -> tuple[NativeInterruptRunner, dict[str, Any]]:
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_labels(*, server_client: Any, session_id: str) -> dict[str, str]:
        del server_client, session_id
        return labels or {}

    monkeypatch.setattr(interrupt_mod, "_session_labels_for_runner_spawn", _fake_labels)
    return _make_runner()


@pytest.mark.asyncio
async def test_antigravity_interrupt_success_wakes_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful antigravity interrupt returns 204 and wakes the parent."""
    fake = _install_fake_antigravity_executor(monkeypatch, outcome=_FakeStopOutcome(ok=True))
    runner, captured = _make_antigravity_runner(monkeypatch)

    resp = await runner.interrupt("antigravity-native", "conv_agy")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert fake.stop_calls == ["conv_agy"]
    assert captured["wakes"] == [("conv_agy", "cancelled", "[System: sub-agent interrupted]")]


@pytest.mark.asyncio
async def test_antigravity_stop_success_wakes_parent_with_stop_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful antigravity stop returns 204 and wakes the parent with a stop message."""
    fake = _install_fake_antigravity_executor(monkeypatch, outcome=_FakeStopOutcome(ok=True))
    runner, captured = _make_antigravity_runner(monkeypatch)

    resp = await runner.stop("antigravity-native", "conv_agy")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert fake.stop_calls == ["conv_agy"]
    assert captured["wakes"] == [("conv_agy", "cancelled", "[System: sub-agent stopped]")]


@pytest.mark.asyncio
async def test_antigravity_interrupt_resolves_bridge_dir_from_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The executor is built from the session's antigravity bridge-id label.

    Mirrors the exact resolution pattern ``runner/app.py`` uses elsewhere for
    antigravity (``ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY`` → ``bridge_dir_for_bridge_id``),
    falling back to the conversation id when no label is set.
    """
    from omnigent.antigravity_native_bridge import ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY

    fake = _install_fake_antigravity_executor(monkeypatch, outcome=_FakeStopOutcome(ok=True))
    runner, _ = _make_antigravity_runner(
        monkeypatch, labels={ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: "bid-xyz"}
    )

    await runner.interrupt("antigravity-native", "conv_agy")

    assert fake.constructed == [("dir/bid-xyz", "conv_agy")]


@pytest.mark.asyncio
async def test_antigravity_interrupt_falls_back_to_conv_id_with_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no bridge-id label, the bridge dir resolves from the conversation id."""
    fake = _install_fake_antigravity_executor(monkeypatch, outcome=_FakeStopOutcome(ok=True))
    runner, _ = _make_antigravity_runner(monkeypatch, labels={})

    await runner.interrupt("antigravity-native", "conv_agy")

    assert fake.constructed == [("dir/conv_agy", "conv_agy")]


@pytest.mark.asyncio
async def test_antigravity_interrupt_failure_returns_503_without_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A visible non-success — not a silent 204 — on any unverified/failed outcome.

    Covers missing/placeholder identity, missing/recycled port, RPC failure,
    ambiguous correlation, and remaining-WAITING alike (the executor collapses
    all of these to ``ok=False`` + a reason; the dispatch must relay a real
    503, never treat an unverified outcome as success).
    """
    import json

    _install_fake_antigravity_executor(
        monkeypatch,
        outcome=_FakeStopOutcome(ok=False, reason="step remained WAITING after reject"),
    )
    runner, captured = _make_antigravity_runner(monkeypatch)

    resp = await runner.interrupt("antigravity-native", "conv_agy")

    assert resp is not None and resp.status_code == 503
    body = json.loads(bytes(resp.body))
    assert body["error"] == "antigravity_native_interrupt_failed"
    assert body["detail"] == "safe:antigravity-native interrupt"
    assert captured["wakes"] == []


@pytest.mark.asyncio
async def test_antigravity_stop_failure_returns_503_with_stop_error_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed antigravity stop uses the ``..._stop_failed`` error code."""
    import json

    _install_fake_antigravity_executor(
        monkeypatch, outcome=_FakeStopOutcome(ok=False, reason="no connect-RPC port")
    )
    runner, captured = _make_antigravity_runner(monkeypatch)

    resp = await runner.stop("antigravity-native", "conv_agy")

    assert resp is not None and resp.status_code == 503
    body = json.loads(bytes(resp.body))
    assert body["error"] == "antigravity_native_stop_failed"
    assert captured["wakes"] == []


@pytest.mark.asyncio
async def test_antigravity_interrupt_resolves_waiting_elicitation_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A rejected WAITING interaction's surfaced elicitation is resolved exactly once.

    When ``stop_cascade`` reports an ``elicitation_id`` (a WAITING interaction was
    explicitly rejected), the dispatch POSTs ``external_elicitation_resolved`` for
    THAT id, exactly once, so the parked web card clears and no in-flight human
    long-poll is left hanging.
    """
    import omnigent.antigravity_native_reader as reader_mod

    resolved_calls: list[tuple[Any, str, str]] = []

    async def _fake_resolve(client: Any, session_id: str, elicitation_id: str) -> None:
        resolved_calls.append((client, session_id, elicitation_id))

    monkeypatch.setattr(reader_mod, "_post_external_elicitation_resolved", _fake_resolve)
    _install_fake_antigravity_executor(
        monkeypatch, outcome=_FakeStopOutcome(ok=True, elicitation_id="elicit_agy_deadbeef")
    )
    runner, captured = _make_antigravity_runner(monkeypatch)

    resp = await runner.interrupt("antigravity-native", "conv_agy")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert len(resolved_calls) == 1
    assert resolved_calls[0][1:] == ("conv_agy", "elicit_agy_deadbeef")
    assert captured["wakes"] == [("conv_agy", "cancelled", "[System: sub-agent interrupted]")]


@pytest.mark.asyncio
async def test_antigravity_interrupt_no_elicitation_does_not_resolve_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain RUNNING-only (or no-op) success never POSTs a resolve with no target id."""
    import omnigent.antigravity_native_reader as reader_mod

    resolved_calls: list[Any] = []
    monkeypatch.setattr(
        reader_mod,
        "_post_external_elicitation_resolved",
        lambda *a, **k: resolved_calls.append((a, k)),
    )
    _install_fake_antigravity_executor(
        monkeypatch, outcome=_FakeStopOutcome(ok=True, elicitation_id=None)
    )
    runner, _ = _make_antigravity_runner(monkeypatch)

    resp = await runner.interrupt("antigravity-native", "conv_agy")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert resolved_calls == []


@pytest.mark.asyncio
async def test_antigravity_repeat_stop_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two consecutive Stops each truthfully report success with no double-wake surprises."""
    fake = _install_fake_antigravity_executor(monkeypatch, outcome=_FakeStopOutcome(ok=True))
    runner, captured = _make_antigravity_runner(monkeypatch)

    first = await runner.stop("antigravity-native", "conv_agy")
    second = await runner.stop("antigravity-native", "conv_agy")

    assert isinstance(first, Response) and first.status_code == 204
    assert isinstance(second, Response) and second.status_code == 204
    assert fake.stop_calls == ["conv_agy", "conv_agy"]
    assert captured["wakes"] == [
        ("conv_agy", "cancelled", "[System: sub-agent stopped]"),
        ("conv_agy", "cancelled", "[System: sub-agent stopped]"),
    ]
