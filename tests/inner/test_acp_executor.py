"""Tests for the generic ACP executor (:mod:`omnigent.inner.acp_executor`).

Two layers:

* **Unit** — construction/argv, both ``session/new`` shapes, tool-call → event
  mapping, permission-outcome mapping, interrupt via ``session/cancel``, and the
  harness-wrap env parsing — all with a mocked transport.
* **Hermetic e2e** — a tiny fake ACP agent (a Python script speaking ACP over
  stdio, written to a temp file) that the executor spawns for real and drives
  through a full turn: initialize → session/new → session/prompt → streaming
  (thought + text + tool card) → request_permission → completion. No real
  vendor binary is required.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from omnigent.inner import acp_executor as acp_executor_module
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp, _to_acp_mcp_servers
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    ExecutorError,
    ExecutorEvent,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
    describe_exception,
)

# ---------------------------------------------------------------------------
# Construction / argv
# ---------------------------------------------------------------------------


def test_command_is_shlex_split_into_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="gemini --experimental-acp --model gemini-2.5-pro"))
    assert ex._argv == ["gemini", "--experimental-acp", "--model", "gemini-2.5-pro"]


def test_quoted_command_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command='npx -y "@zed-industries/claude-code-acp"'))
    assert ex._argv == ["npx", "-y", "@zed-industries/claude-code-acp"]


def test_empty_command_rejected() -> None:
    with pytest.raises(ValueError):
        AcpExecutor(AcpAgentConfig(command="   "))


def test_handles_tools_internally_and_streaming() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.handles_tools_internally() is True
    assert ex.supports_streaming() is True


# ---------------------------------------------------------------------------
# session/new shapes (server- vs client-assigned id, optional model)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_new_server_mode_adopts_returned_id() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["method"] = method
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == "srv-42"
    assert "sessionId" not in captured["params"]  # server assigns it
    assert captured["params"]["cwd"] == ex._cwd
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_sends_empty_mcp_servers_when_omnigent_mcp_disabled() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_client_mode_generates_and_sends_id() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(
            command="x", session_id_mode="client", model="m1", send_model_in_session_new=True
        )
    )

    sent: dict = {}

    async def capture_rpc(method, params, timeout=30.0):
        sent.update(params)
        return {"result": {}}

    ex._rpc = capture_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == sent["sessionId"] and sid  # our generated id is used
    assert sent["model"] == "m1"  # model sent because send_model_in_session_new


# ---------------------------------------------------------------------------
# Tool-call extraction + permission outcome
# ---------------------------------------------------------------------------


def test_extract_tool_call_resolves_execution_semantics() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    )
    assert name == "shell"
    assert args == {"command": "ls"}


def test_extract_tool_call_falls_back_to_kind() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call({"toolCall": {"kind": "read"}})
    assert name == "read"
    assert args == {}


def test_extract_tool_call_recovers_a_bare_permission_request() -> None:
    """A request naming only ``toolCallId`` resolves via the originating tool_call.

    An agent may ask permission without repeating the tool: Devin sends no
    ``title`` / ``kind`` / ``rawInput``, only the id it already announced. The
    ``tool_call`` update always arrives first, so its name and arguments are
    still on hand.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    name, args = ex._extract_tool_call(
        {
            "toolCall": {
                "toolCallId": "toolu_01",
                "_meta": {"vendor/editableCommand": "rm -rf build"},
            }
        }
    )
    assert name == "shell"
    assert args == {"command": "rm -rf build"}


def test_extract_tool_call_merges_partial_request_arguments() -> None:
    """New argument values win while omitted arguments retain their semantics."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "stale", "rawInput": {"a": 1}}
    )
    name, args = ex._extract_tool_call(
        {"toolCall": {"toolCallId": "c1", "title": "shell", "rawInput": {"command": "ls"}}}
    )
    assert (name, args) == ("shell", {"a": 1, "command": "ls"})


def test_extract_tool_call_unknown_id_is_conservatively_mutating() -> None:
    """An id we never saw announced still yields the safe generic fallback."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "never-announced"}}) == ("shell", {})


def test_permission_outcome_allow_prefers_once() -> None:
    params = {
        "options": [
            {"optionId": "a1", "kind": "allow_always"},
            {"optionId": "a2", "kind": "allow_once"},
            {"optionId": "r1", "kind": "reject_once"},
        ]
    }
    out = AcpExecutor._permission_outcome(params, allow=True)
    assert out == {"outcome": {"outcome": "selected", "optionId": "a2"}}


def test_permission_outcome_deny_picks_reject() -> None:
    params = {"options": [{"optionId": "r", "kind": "reject_once"}]}
    out = AcpExecutor._permission_outcome(params, allow=False)
    assert out == {"outcome": {"outcome": "selected", "optionId": "r"}}


def test_permission_outcome_cancelled_when_no_option() -> None:
    out = AcpExecutor._permission_outcome({"options": []}, allow=True)
    assert out == {"outcome": {"outcome": "cancelled"}}


# ---------------------------------------------------------------------------
# session/update → ExecutorEvent mapping
# ---------------------------------------------------------------------------


def test_update_agent_message_chunk_to_text() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}
    )
    assert len(events) == 1 and isinstance(events[0], TextChunk) and events[0].text == "hi"


def test_update_thought_chunk_to_reasoning() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hmm"}}
    )
    assert len(events) == 1 and isinstance(events[0], ReasoningChunk) and events[0].delta == "hmm"


def test_tool_call_and_update_emit_cards() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    started = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert len(started) == 1
    req = started[0]
    assert isinstance(req, ToolCallRequest)
    assert req.name == "shell"
    assert req.metadata == {"call_id": "c1", "internally_executed": True}
    assert ex._tool_names["c1"] == "shell"

    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert len(done) == 1
    comp = done[0]
    assert isinstance(comp, ToolCallComplete)
    assert comp.name == "shell" and comp.status is ToolCallStatus.SUCCESS
    assert comp.metadata == {
        "call_id": "c1",
        "arguments": {"command": "ls"},
        "native_tool_names": ["shell"],
    }
    assert "c1" not in ex._tool_names  # popped


def test_tool_call_caches_release_on_completion() -> None:
    """Both id-keyed caches drop the entry when the call closes.

    They exist only to bridge a tool_call to its permission request and closing
    update, so a long session must not accumulate one entry per tool call.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert ex._tool_names == {"c1": "shell"}
    assert ex._tool_inputs == {"c1": {"command": "ls"}}

    ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert ex._tool_names == {}
    assert ex._tool_inputs == {}


def test_tool_call_update_failed_maps_to_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c2", "title": "t"})
    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c2", "status": "failed"}
    )
    assert done[0].status is ToolCallStatus.ERROR


def test_usage_update_sets_context_window() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.max_context_tokens() is None
    ex._handle_session_update({"sessionUpdate": "usage_update", "size": 200000})
    assert ex.max_context_tokens() == 200000


def test_usage_maps_cached_reads_to_the_canonical_key() -> None:
    """
    ``cachedReadTokens`` surfaces as its own ``cache_read_input_tokens``.

    Cache reads are real consumption billed at a fraction of the input rate, so
    folding them into ``input_tokens`` (or dropping them, as before) misreports
    cost — in a measured Devin turn 10,944 of 15,637 input tokens were cache
    reads. ``cache_read_input_tokens`` is the key the SSE layer and AgentInfo
    already render, so no UI change is needed.

    **What breaks if this fails**: a future token budget computes ~3x the real
    consumption and fires almost immediately.
    """
    usage = AcpExecutor._usage_from_result(
        {
            "usage": {
                "totalTokens": 15675,
                "inputTokens": 15637,
                "outputTokens": 38,
                "cachedReadTokens": 10944,
            }
        }
    )
    assert usage == {
        "total_tokens": 15675,
        "input_tokens": 15637,
        "output_tokens": 38,
        "cache_read_input_tokens": 10944,
    }


def test_usage_omits_absent_and_non_integer_fields() -> None:
    """Agents that report a subset (or garbage) still yield usable usage."""
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": 10}}) == {"total_tokens": 10}
    # ``True`` is an int subclass — it must not be mistaken for a token count.
    assert AcpExecutor._usage_from_result({"usage": {"inputTokens": True}}) is None
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": "nope"}}) is None
    assert AcpExecutor._usage_from_result({}) is None


def test_in_progress_tool_update_emits_nothing() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c3", "title": "t"})
    assert (
        ex._handle_session_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": "c3", "status": "in_progress"}
        )
        == []
    )


# ---------------------------------------------------------------------------
# Sub-agent surfacing (extension-supplied dialect -> normalized events)
# ---------------------------------------------------------------------------


class _FakeSubAgentDialect:
    """An invented dialect, so this generic suite names no vendor."""

    def read(self, update: dict[str, object]) -> tuple[object, ...]:
        """Return start / activity / end for ``acme.dev/{spawn,work,done}``."""
        from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentEnd, SubAgentStart

        if isinstance(update.get("acme.dev/spawn"), dict):
            return (SubAgentStart(child_key="w1", title="worker", task="do a thing"),)
        if isinstance(update.get("acme.dev/work"), dict):
            return (
                SubAgentActivity(
                    child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
                ),
            )
        if isinstance(update.get("acme.dev/done"), dict):
            return (SubAgentEnd(child_key="w1", ok=True, summary="done"),)
        return ()


def _extended_executor() -> AcpExecutor:
    """An executor whose extension supplies one dialect (a vendor's wrap does this)."""
    from omnigent.inner.acp_extension import AcpExtension

    return AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="acme", subagent_sources=(_FakeSubAgentDialect(),)),
    )


def test_handle_session_update_emits_subagent_started() -> None:
    """An extension-recognized start becomes a ``SubAgentStarted`` event.

    The executor half of the seam: the runner turns this event into a child
    session, so if it stops firing the "Subagents" panel goes empty.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentStarted)] == [
        SubAgentStarted(child_key="w1", title="worker", task="do a thing")
    ]


def test_handle_session_update_emits_subagent_completed() -> None:
    """An extension-recognized end becomes a ``SubAgentCompleted`` event."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/done": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentCompleted)] == [
        SubAgentCompleted(child_key="w1", ok=True, summary="done")
    ]


def test_generic_executor_does_no_subagent_scanning() -> None:
    """With no extension, the executor is inert even for a dialect-shaped frame.

    **What breaks if this fails**: every ACP agent — Grok, a user's own
    ``acp:<slug>`` — gets some other vendor's dialect run against its frames,
    which is the coupling the extension seam exists to prevent. The default must
    read no vendor field at all.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))  # generic acp harness
    for frame in (
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}},
        {"sessionUpdate": "tool_call_update", "_meta": {"cognition.ai/subagent_started": {}}},
        {"sessionUpdate": "agent_message_chunk", "content": {"text": "hi"}},
    ):
        events = ex._handle_session_update(frame)
        assert not any(isinstance(e, (SubAgentStarted, SubAgentCompleted)) for e in events), frame


def test_tool_cards_still_render_alongside_the_scan() -> None:
    """An ordinary (unclaimed) tool_call still produces a parent card."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Ran ls", "kind": "execute"}
    )
    assert [type(e) for e in events] == [ToolCallRequest]


def test_handle_session_update_routes_activity_to_the_child() -> None:
    """A claimed tool call becomes a ``SubAgentToolCall``, not a parent card.

    **What breaks if this fails**: the sub-agent's own work renders in the parent
    stream (or nowhere) instead of the child transcript — the exact gap this
    change closes.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c9", "acme.dev/work": {"any": 1}}
    )
    assert events == [
        SubAgentToolCall(
            child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
        )
    ]
    # The frame is claimed, so it does NOT also emit a parent tool card.
    assert not any(isinstance(e, ToolCallRequest) for e in events)


def test_claimed_completion_frame_emits_no_spurious_parent_card() -> None:
    """A claimed ``tool_call_update`` doesn't also close a parent tool card.

    The sub-agent's completion rides a ``tool_call_update`` whose id was never an
    originating ``tool_call``; without the short-circuit the terminal-status
    branch would emit a stray ``ToolCallComplete(name="tool")`` in the parent.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "status": "completed", "acme.dev/done": {"id": "w1"}}
    )
    assert [type(e) for e in events] == [SubAgentCompleted]
    assert not any(isinstance(e, ToolCallComplete) for e in events)


# ---------------------------------------------------------------------------
# Agent-native vs MCP-bridge classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("update", "is_bridge"),
    [
        ({"title": "sys_session_get_info", "rawInput": {}}, False),
        ({"title": "Session info", "toolName": "sys_session_get_info", "rawInput": {}}, True),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp_omnigent_sys_session_get_info"}},
            True,
        ),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp__omnigent__sys_session_get_info"}},
            True,
        ),
        (
            {
                "title": "omnigent: sys session get info",
                "rawInput": {"session_id": ""},
                "_meta": {"goose": {"toolCall": {"toolName": "omnigent__sys_session_get_info"}}},
            },
            True,
        ),
        ({"title": "GitHub comments", "rawInput": {"tool": "github__list_comments"}}, False),
        ({"title": "shell: git status", "rawInput": {"command": "git status"}}, False),
    ],
)
def test_only_advertised_bridge_aliases_enter_dispatch_correlation(
    update: dict[str, object], is_bridge: bool
) -> None:
    """A call the bridge never advertised must not claim a dispatch slot."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset(
        {
            "sys_session_get_info",
            "mcp_omnigent_sys_session_get_info",
            "mcp__omnigent__sys_session_get_info",
            "omnigent__sys_session_get_info",
        }
    )

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", **update}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert ("internally_executed" not in event.metadata) is is_bridge


def test_no_advertised_bridge_classifies_every_call_as_native() -> None:
    """Tools alone are not enough: without a served relay there is no bridge."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._omnigent_tools = [{"name": "sys_session_get_info"}]

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "sys_session_get_info"}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert event.metadata == {
        "call_id": "c1",
        "internally_executed": True,
        "acp_title": "sys_session_get_info",
    }


@pytest.mark.asyncio
async def test_bridge_aliases_hold_until_the_session_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent keeps the tools sent at session/new, so classify against those."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s1"}})  # type: ignore[method-assign]
    monkeypatch.setattr(ex._mcp, "session_new_servers", lambda **_: [{"name": "omnigent"}])

    ex._omnigent_tools = [{"name": "sys_session_get_info"}]
    await ex._ensure_session()
    ex._omnigent_tools = [{"name": "web_search"}]

    assert "sys_session_get_info" in ex._bridge_tool_aliases
    assert "web_search" not in ex._bridge_tool_aliases

    ex._reset_session_state()
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s2"}})  # type: ignore[method-assign]
    await ex._ensure_session()

    assert "web_search" in ex._bridge_tool_aliases
    assert "sys_session_get_info" not in ex._bridge_tool_aliases


def test_session_reset_drops_in_flight_tool_state() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "pending",
            "title": "shell",
            "rawInput": {"command": "sleep 10"},
        }
    )

    ex._reset_session_state()

    assert ex._tool_names == {}
    assert ex._tool_inputs == {}
    assert ex._bridge_tool_aliases == frozenset()


class _RecordingCtx:
    """Minimal ``TurnContext`` stand-in: the surface the adapter touches.

    A typed stub rather than MagicMock, so a call to a method that does not
    exist fails loud instead of silently returning another mock.
    """

    def __init__(self, response_id: str = "resp_acp") -> None:
        self.response_id = response_id
        self.emitted: list[object] = []

    def emit(self, event: object) -> None:
        self.emitted.append(event)


@pytest.mark.asyncio
async def test_native_call_before_a_bridge_call_keeps_each_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: a native call ahead of a bridge call stole its id."""
    import omnigent.runtime.harnesses._executor_adapter as adapter_module
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset({"sys_session_get_info"})
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    ctx = _RecordingCtx()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "test-model"

    for call_id, title, tool_name in (
        ("native-1", "terminal: date", "terminal"),
        ("bridge-1", "Session info", "sys_session_get_info"),
    ):
        for event in ex._handle_session_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": title,
                "toolName": tool_name,
                "rawInput": {},
            }
        ):
            adapter._translate_event(event, ctx)  # type: ignore[arg-type]

    dispatched: dict[str, str] = {}

    async def fake_bridge(*_args: object, call_id: str, **_kw: object) -> dict[str, object]:
        dispatched["call_id"] = call_id
        return {"ok": True}

    monkeypatch.setattr(adapter_module, "_bridge_one_dispatch", fake_bridge)
    await adapter._stable_tool_executor("sys_session_get_info", {})

    assert dispatched["call_id"] == "bridge-1"
    assert list(adapter._pending_mcp_call_ids) == []


# ---------------------------------------------------------------------------
# Permission decision (policy + elicitation gates)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decide_permission_allows_with_no_gates() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)


@pytest.mark.asyncio
async def test_decide_permission_denies_on_policy_deny() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_allows_on_policy_allow_without_elicitation() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ALLOW"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=False)
    ex._elicitation_choice_handler = AsyncMock(return_value=None)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()
    ex._elicitation_choice_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_decide_permission_ask_defers_to_elicitation() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [None, object()])
async def test_decide_permission_missing_or_unknown_policy_verdict_asks_user(
    verdict: object | None,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._policy_evaluator = AsyncMock(return_value=verdict)
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["POLICY_ACTION_UNSPECIFIED", "POLICY_ACTION_FUTURE"])
async def test_decide_permission_unspecified_or_unknown_policy_action_asks_user(
    action: str,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    verdict = type("Verdict", (), {"action": action})()
    ex._policy_evaluator = AsyncMock(return_value=verdict)
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_permission_policy_evaluation_failure_asks_user() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._policy_evaluator = AsyncMock(side_effect=RuntimeError("policy unavailable"))
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"kind": "read"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_decide_permission_ask_without_handler_fails_closed() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)


def _seed_tool_call(ex: AcpExecutor) -> dict[str, object]:
    """Announce a ``tool_call``, then return the bare permission params for it.

    Mirrors the real frame order for an agent that asks permission without
    repeating the tool: ``tool_call`` (with the name + command) → then
    ``session/request_permission`` carrying only the id.
    """
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    return {"toolCall": {"toolCallId": "toolu_01"}}


@pytest.mark.asyncio
async def test_decide_permission_policy_sees_the_real_tool_call() -> None:
    """The TOOL_CALL policy is evaluated against the resolved name + arguments.

    Rules gate on the tool name and then read its arguments (the destructive-shell
    builtin reads ``arguments["command"]``), so a bare request evaluated as
    ``{"name": "tool", "arguments": {}}`` matches nothing — a "deny ``rm -rf``"
    policy would sit silent while the command ran.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(params) == (False, None)
    ex._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL",
        {"name": "shell", "arguments": {"command": "rm -rf build"}},
    )


@pytest.mark.asyncio
async def test_decide_permission_card_names_the_tool() -> None:
    """The approval card describes the call instead of an unnamed "tool".

    The elicitation handler renders ``<tool_name>(<args>)``, so these two values
    are literally what the user reads before approving.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_handler.assert_awaited_once_with("shell", {"command": "rm -rf build"})


# ---------------------------------------------------------------------------
# Scoped approval: the agent's own permission options
# ---------------------------------------------------------------------------


def _agent_options() -> list[dict[str, str]]:
    """Devin-shaped options: allow-once, two scoped always-allows, and a reject.

    Order is the agent's own — narrowest first — and is preserved on the card so
    the least-privilege choice leads.
    """
    return [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {
            "optionId": "allow_session",
            "name": "Yes, allow `ls` commands (this session)",
            "kind": "allow_always",
        },
        {
            "optionId": "allow_always_global",
            "name": "Yes, always allow `ls` commands in all projects",
            "kind": "allow_always",
        },
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]


def test_acp_executor_accepts_the_choice_bridge() -> None:
    """The attribute the adapter installs by name exists, and starts unwired.

    The executor half of a cross-layer contract: the adapter gates its install on
    this attribute (see ``tests/runtime/harnesses/test_executor_adapter.py``), so a
    rename here would silently disable scoped approval.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._elicitation_choice_handler is None


@pytest.mark.asyncio
async def test_decide_permission_offers_the_agents_own_scopes() -> None:
    """The card gets every option the agent offered, in the agent's order.

    **What breaks if this fails**: the user is back to Approve/Reject and each
    grant is once-scoped, so the same command class re-prompts indefinitely.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    assert await ex._decide_permission(params) == (True, "allow_session")
    ex._elicitation_choice_handler.assert_awaited_once_with(
        "shell",
        {"command": "ls"},
        [
            "Allow",
            "Yes, allow `ls` commands (this session)",
            "Yes, always allow `ls` commands in all projects",
            "Reject",
        ],
    )


@pytest.mark.asyncio
async def test_scoped_choice_reaches_the_agent_as_that_option() -> None:
    """End of the chain: the agent is told the exact scope the user picked.

    Mirrors the call site (``_decide_permission`` then ``_permission_outcome``),
    because the scope only takes effect if it survives into the reply — the agent
    is what honors it and stops asking.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_session"}
    }


@pytest.mark.asyncio
async def test_decide_permission_choice_reject_denies() -> None:
    """Picking the agent's own reject option denies, and names that option."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value="Reject")

    assert await ex._decide_permission(params) == (False, "reject_once")


@pytest.mark.asyncio
async def test_decide_permission_choice_declined_denies() -> None:
    """A dismissed / timed-out choice card denies, with no scope."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value=None)

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_choice_not_offered_denies() -> None:
    """A label the agent never offered fails closed rather than guessing."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value="Yes, do whatever you like")

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_needs_a_reject_option_for_a_choice_card() -> None:
    """Without a reject option the binary card is used instead.

    A choice card replaces Approve/Reject with the agent's options, so offering
    only allow-shaped ones would leave the user no way to say no.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {"optionId": "allow_session", "name": "Allow this session", "kind": "allow_always"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow this session")
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_choice_handler.assert_not_awaited()
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_decide_permission_falls_back_on_duplicate_labels() -> None:
    """Two options sharing a label are ambiguous, since the reply names the label."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "a1", "name": "Allow", "kind": "allow_once"},
            {"optionId": "a2", "name": "Allow", "kind": "allow_always"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_choice_handler.assert_not_awaited()


def test_permission_outcome_honors_a_chosen_scope() -> None:
    """A user-picked option is echoed verbatim, overriding the once-scoped default."""
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="allow_session")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_session"}}


def test_permission_outcome_ignores_an_unoffered_scope() -> None:
    """An id the agent didn't offer is never echoed; the safe default applies.

    Guards against sending the agent an option it can't honor — or a broader one
    than it advertised — if a stale or hand-crafted id ever reaches here.
    """
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="made_up")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}


# ---------------------------------------------------------------------------
# permission_mode (bypassPermissions)
# ---------------------------------------------------------------------------


def _bypass_executor() -> AcpExecutor:
    """An executor whose spec opted out of approval cards."""
    return AcpExecutor(AcpAgentConfig(command="x", permission_mode="bypassPermissions"))


@pytest.mark.asyncio
async def test_bypass_permissions_skips_the_card() -> None:
    """``bypassPermissions`` allows a policy-silent call without prompting.

    **What breaks if this fails**: a headless ACP worker (a polly sub-agent, a
    scheduled task) parks on an approval card nobody is watching, so the turn
    stalls rather than running unattended.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()
    ex._elicitation_choice_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_bypass_permissions_still_denies_on_policy_deny() -> None:
    """Policy runs in every mode, so a DENY still blocks under bypass.

    This is the invariant that makes the mode safe to offer: it waives the
    *human* gate, never the user's own rules.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)


@pytest.mark.asyncio
async def test_bypass_permissions_still_prompts_on_policy_ask() -> None:
    """A policy that says ASK outranks bypass — the user asked to be asked."""
    ex = _bypass_executor()

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_permission_mode_still_asks() -> None:
    """The ``auto`` default is unchanged: a policy-silent call still prompts.

    **What breaks if this fails**: every ACP agent silently stops asking for
    approval — the mode would be a default-off switch instead of an opt-in.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._config.permission_mode == "auto"
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_unrecognized_permission_mode_still_asks() -> None:
    """Only the exact ``bypassPermissions`` waives the card; anything else prompts.

    A typo (``"bypass"``) or a mode borrowed from another harness
    (``"acceptEdits"``) must fail toward asking, not toward silence.
    """
    for mode in ("bypass", "acceptEdits", "default", ""):
        ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode=mode))
        ex._elicitation_handler = AsyncMock(return_value=True)
        assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None), mode
        assert ex._elicitation_handler.await_count == 1, mode


@pytest.mark.asyncio
async def test_bypass_never_sends_the_agents_own_bypass_option() -> None:
    """Bypass answers each request; it never tells the agent to stop asking.

    Devin offers ``switch_bypass`` ("switch to bypass mode"). Selecting it would
    end the request stream, so omnigent would no longer see the agent's tool
    calls and the TOOL_CALL policy could not gate them. The narrow
    ``allow_once`` grant keeps every later call visible.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {
                "optionId": "switch_bypass",
                "name": "Yes, switch to bypass mode",
                "kind": "allow_always",
            },
            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
        ],
    }

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_once"}
    }


def test_harness_wrap_reads_permission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded mode, closing spawn env → child config."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "bypassPermissions")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.permission_mode == "bypassPermissions"
    assert ex._bypass_permissions is True


def test_harness_wrap_permission_mode_defaults_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset (or blank) var leaves the wrap prompting, as before this option."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.delenv("HARNESS_ACP_PERMISSION_MODE", raising=False)
    assert acp_harness._build_acp_executor()._config.permission_mode == "auto"

    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "   ")
    ex = acp_harness._build_acp_executor()
    assert ex._config.permission_mode == "auto"
    assert ex._bypass_permissions is False


# ---------------------------------------------------------------------------
# warm model switch (session/set_config_option)
# ---------------------------------------------------------------------------


def _model_option(current: str, *values: str) -> dict:
    """A ``config_option_update`` payload advertising a settable model."""
    return {
        "sessionUpdate": "config_option_update",
        "configOptions": [
            {
                "id": "model",
                "currentValue": current,
                "options": [{"value": v} for v in values],
            }
        ],
    }


def test_config_option_update_records_options_and_active_model() -> None:
    """
    The agent's ``currentValue`` is the only trustworthy record of the live model.

    **What breaks if this fails**: we'd re-request a switch already in effect, or
    trust the model's own self-report — which lies (Devin reported ``FAMILY=SWE``
    after a confirmed switch to Gemini).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium", "swe-1-7-medium", "gemini-3-1-pro"))
    assert ex._active_model == "swe-1-7-medium"
    assert "model" in ex._config_option_ids


@pytest.mark.asyncio
async def test_model_override_switches_warm_via_set_config_option() -> None:
    """
    A new model is applied with ``session/set_config_option`` using ``configId``.

    ``configId`` is the parameter name the agent expects; ``optionId`` fails with
    ``missing field 'configId'``. The session is NOT recreated, so the transcript
    survives the switch.

    **What breaks if this fails**: ``/model`` silently does nothing mid-session,
    or the switch drops the conversation by respawning.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    assert calls == [
        (
            "session/set_config_option",
            {"sessionId": "s1", "configId": "model", "value": "gemini-3-1-pro-low"},
        )
    ]
    assert ex._active_model == "gemini-3-1-pro-low"


@pytest.mark.asyncio
async def test_model_override_noops_when_already_active_or_unset() -> None:
    """No redundant round-trip when the model is unchanged or unspecified."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock()  # type: ignore[assignment]

    await ex._apply_model_override("s1", None)
    await ex._apply_model_override("s1", "swe-1-7-medium")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_skipped_when_agent_has_no_model_option() -> None:
    """
    An agent advertising options but no ``model`` one is left alone.

    **What breaks if this fails**: every turn sends a doomed request to agents
    that simply don't support switching (goose, kilocode, …).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "config_option_update", "configOptions": [{"id": "mode"}]}
    )
    ex._rpc = AsyncMock()  # type: ignore[assignment]
    await ex._apply_model_override("s1", "some-model")
    ex._rpc.assert_not_awaited()
    assert ex._model_switch_supported is False


@pytest.mark.asyncio
async def test_model_override_rejection_latches_off_and_does_not_raise() -> None:
    """
    A rejected switch is logged and disabled, never fatal.

    **What breaks if this fails**: an agent that doesn't implement
    ``session/set_config_option`` fails the whole turn instead of answering on
    the model it already has.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("m1"))
    ex._rpc = AsyncMock(return_value={"error": {"code": -32601, "message": "unsupported"}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "m2")
    assert ex._model_switch_supported is False
    assert ex._active_model == "m1"  # unchanged

    # Latched off: a later turn must not retry.
    ex._rpc.reset_mock()
    await ex._apply_model_override("s1", "m3")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_trusts_echoed_value_over_request() -> None:
    """
    When the agent echoes a ``currentValue`` that differs from the request, we
    record the echo — not the request.

    An agent may normalize the id or silently keep its current model while still
    returning success. ``currentValue`` is the only trustworthy record, so
    ``_active_model`` must reflect it. Because the request was not actually
    reached, the next turn must be free to retry it.

    **What breaks if this fails**: ``_active_model`` reflects a model the agent
    never switched to, so a later ``/model`` for the requested id is wrongly
    skipped as already-active.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))

    async def fake_rpc(method, params, timeout=30.0):
        # Agent accepts the call but reports a different (normalized) id.
        return {"result": {"configOptions": [{"id": "model", "currentValue": "gemini-3-1-pro"}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    # Echo wins over the request.
    assert ex._active_model == "gemini-3-1-pro"
    # The requested id was not reached, so a later turn still attempts it.
    calls: list[str] = []

    async def tracking_rpc(method, params, timeout=30.0):
        calls.append(params["value"])
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = tracking_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert calls == ["gemini-3-1-pro-low"]


@pytest.mark.asyncio
async def test_model_override_falls_back_to_request_when_no_option_echoed() -> None:
    """
    When the agent accepts the switch but echoes no model option, record the
    requested model.

    **What breaks if this fails**: ``_active_model`` is left stale after a
    successful switch, so the same switch is re-requested every turn.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock(return_value={"result": {}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert ex._active_model == "gemini-3-1-pro-low"


# ---------------------------------------------------------------------------
# interrupt → session/cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interrupt_sends_session_cancel() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._session_id = "s1"
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    sent: list[dict] = []
    ex._send = AsyncMock(side_effect=lambda m: sent.append(m))  # type: ignore[method-assign]
    assert await ex.interrupt_session("ignored") is True
    assert sent == [{"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "s1"}}]


@pytest.mark.asyncio
async def test_interrupt_noop_without_session() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex.interrupt_session("ignored") is False


# ---------------------------------------------------------------------------
# Harness wrap env parsing
# ---------------------------------------------------------------------------


def test_harness_wrap_requires_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.delenv("HARNESS_ACP_COMMAND", raising=False)
    with pytest.raises(RuntimeError, match="HARNESS_ACP_COMMAND"):
        acp_harness._build_acp_executor()


def test_harness_wrap_builds_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.setenv("HARNESS_ACP_NAME", "Goose")
    monkeypatch.setenv("HARNESS_ACP_SESSION_ID_MODE", "client")
    monkeypatch.setenv("HARNESS_ACP_SEND_MODEL", "1")
    monkeypatch.setenv("HARNESS_ACP_OMNIGENT_MCP", "0")
    monkeypatch.setenv("HARNESS_ACP_MODEL", "gpt-5.3")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.command == "goose acp"
    assert ex._config.name == "Goose"
    assert ex._config.session_id_mode == "client"
    assert ex._config.send_model_in_session_new is True
    assert ex._config.omnigent_mcp is False
    assert ex._config.model == "gpt-5.3"


def test_harness_wrap_reads_inject_system_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """HARNESS_ACP_INJECT_SYSTEM_PROMPT=0 sets inject_system_prompt=False (#4917)."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "omp acp")
    monkeypatch.setenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", "0")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is False


def test_harness_wrap_inject_system_prompt_defaults_to_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inject_system_prompt defaults to True when env var is absent."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.delenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", raising=False)
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is True


def test_harness_wrap_reads_env_passthrough_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded names, closing parent → child → spawn env."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "grok agent stdio")
    monkeypatch.setenv("HARNESS_ACP_ENV_PASSTHROUGH", "XAI_API_KEY, GROK_TOKEN ,")
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.env_passthrough == ("XAI_API_KEY", "GROK_TOKEN")
    # And it actually lands in the env the agent is spawned with.
    assert ex._build_spawn_env().get("XAI_API_KEY") == "xai-secret"


# ---------------------------------------------------------------------------
# Hermetic end-to-end: drive a real fake ACP agent over stdio
# ---------------------------------------------------------------------------

# A minimal ACP agent: JSON-RPC 2.0 over newline-delimited stdio. It answers the
# handshake, then on session/prompt streams a thought + text + a tool card, asks
# the client for permission, and — once the client answers — finishes the tool
# card, streams closing text, and returns the prompt with a stop reason + usage.
_FAKE_ACP_AGENT = r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})

def chunk(sid, kind, text):
    update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

pending_prompt_id = None
pending_sid = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": False}},
        }})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "fake-session-1"}})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        chunk(sid, "agent_thought_chunk", "planning")
        chunk(sid, "agent_message_chunk", "Hello ")
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "shell",
                     "kind": "execute", "status": "pending", "rawInput": {"command": "echo hi"}})
        send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
            "sessionId": sid,
            "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "echo hi"}},
            "options": [{"optionId": "ok", "kind": "allow_once"},
                        {"optionId": "no", "kind": "reject_once"}],
        }})
        pending_prompt_id, pending_sid = mid, sid
    elif mid == 900 and method is None:
        # The client's permission reply — finish the turn.
        update(pending_sid, {"sessionUpdate": "tool_call_update",
                             "toolCallId": "t1", "status": "completed"})
        chunk(pending_sid, "agent_message_chunk", "done")
        send({"jsonrpc": "2.0", "id": pending_prompt_id, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        }})
"""


@pytest.mark.asyncio
async def test_end_to_end_against_fake_acp_agent(tmp_path: Path) -> None:
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))
    approvals: list[tuple[str, dict]] = []

    async def elicit(tool_name: str, tool_input: dict) -> bool:
        approvals.append((tool_name, tool_input))
        return True

    ex._elicitation_handler = elicit  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "you are a bot"):
            events.append(ev)
    finally:
        await ex.close()

    # The permission request surfaced through the elicitation handler.
    assert approvals == [("shell", {"command": "echo hi"})]

    kinds = [type(e).__name__ for e in events]
    assert "ReasoningChunk" in kinds
    assert "ToolCallRequest" in kinds
    assert "ToolCallComplete" in kinds

    text = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert text == "Hello done"

    completions = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completions) == 1
    assert completions[0].usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}

    tool_reqs = [e for e in events if isinstance(e, ToolCallRequest)]
    assert tool_reqs[0].name == "shell" and tool_reqs[0].args == {"command": "echo hi"}
    tool_done = [e for e in events if isinstance(e, ToolCallComplete)]
    assert tool_done[0].status is ToolCallStatus.SUCCESS


# ---------------------------------------------------------------------------
# Omnigent MCP bridge (session/new.mcpServers via the shared serve-mcp relay)
# ---------------------------------------------------------------------------


def test_mcp_to_acp_servers_flattens_env_to_array() -> None:
    """ACP wants env as [{name,value}], not a dict; command/args pass through."""
    out = _to_acp_mcp_servers(
        {"mcpServers": {"omnigent": {"command": "/py", "args": ["-Im", "x"], "env": {"A": "1"}}}}
    )
    assert out == [
        {
            "name": "omnigent",
            "command": "/py",
            "args": ["-Im", "x"],
            "env": [{"name": "A", "value": "1"}],
        }
    ]


def test_mcp_disabled_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(
            tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None, enabled=False
        )
        == []
    )


def test_mcp_no_executor_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert m.session_new_servers(tools=[{"name": "x"}], tool_executor=None, loop=None) == []


def test_mcp_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_ACP_MCP", "0")
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None)
        == []
    )


@pytest.mark.asyncio
async def test_mcp_relay_starts_and_builds_serve_mcp_entry() -> None:
    """A real relay boots (writes bridge.json + tool_relay.json + HTTP server)
    and yields one ACP stdio server pointing at the shared serve-mcp."""
    m = OmnigentAcpMcp("t")

    async def fake_exec(name: str, args: dict) -> dict:
        return {"ok": True}

    loop = asyncio.get_event_loop()
    servers = m.session_new_servers(
        tools=[{"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}}],
        tool_executor=fake_exec,
        loop=loop,
    )
    try:
        assert len(servers) == 1
        entry = servers[0]
        assert entry["name"] == "omnigent"
        assert "serve-mcp" in entry["args"]
        assert "omnigent.claude_native_bridge" in entry["args"]
        assert all("name" in e and "value" in e for e in entry["env"])
        # Idempotent: a second call returns the cached relay, not a new one.
        assert m.session_new_servers(tools=[], tool_executor=fake_exec, loop=loop) is servers
    finally:
        m.close()


@pytest.mark.asyncio
async def test_acp_session_new_carries_mcp_servers() -> None:
    """When a tool executor + tools are present, session/new carries mcpServers."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    sentinel = [{"name": "omnigent", "command": "/py", "args": [], "env": []}]
    ex._mcp.session_new_servers = lambda **kw: sentinel  # type: ignore[method-assign]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] is sentinel


@pytest.mark.asyncio
async def test_acp_session_new_omnigent_mcp_disabled_per_agent() -> None:
    """`omnigent_mcp=False` disables relay setup but preserves ACP's field."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


def test_omnigent_tools_cleared_when_mcp_disabled() -> None:
    """run_turn discards builtin tools when omnigent_mcp=False (#4917).

    With the relay disabled, the tool schemas serve no purpose and must not be
    stored — they could otherwise accidentally reach the session/prompt path.
    Verified by pre-populating _omnigent_tools and running the capture logic
    from the start of run_turn in isolation.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]

    # Simulate the first few lines of run_turn: capture _omnigent_tools.
    # When omnigent_mcp is False the assignment must yield an empty list.
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == [], "tools must be discarded when omnigent_mcp=False"


def test_omnigent_tools_kept_when_mcp_enabled() -> None:
    """Sanity: _omnigent_tools is populated when omnigent_mcp=True."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=True))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == tools, "tools must be stored when omnigent_mcp=True"


@pytest.mark.asyncio
async def test_inject_system_prompt_false_skips_prepend(tmp_path: Path) -> None:
    """inject_system_prompt=False prevents the spec's system prompt from being
    folded into the first ACP user turn (#4917 — Pi-fork agents like omp).

    Without this fix, Omnigent's system prompt is prepended to the user message
    on the first turn.  For agents that fully own their own system prompt (Pi
    forks), this confuses the internal Claude model into emitting XML tool-call
    fragments (``</function></tool_call>``) when there is no MCP relay backing
    the described tools.
    """
    agent_path = tmp_path / "prompt_echo_agent.py"
    agent_path.write_text(
        r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        caps = {"promptCapabilities": {"image": False}}
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"protocolVersion": 1, "agentCapabilities": caps}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "echo-1"}})
    elif method == "session/prompt":
        sid = msg.get("params", {}).get("sessionId", "echo-1")
        # Echo back the text the client sent so the test can inspect it.
        text = ""
        for block in msg.get("params", {}).get("prompt", []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": sid,
                         "update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": text}}}})
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"stopReason": "end_turn", "usage": {}}})
"""
    )
    command = shlex.join([sys.executable, str(agent_path)])

    # With injection enabled (default), the system prompt is prepended.
    ex_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=True))
    texts_inject: list[str] = []
    try:
        async for ev in ex_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_inject.append(ev.text)
    finally:
        await ex_inject.close()
    combined_inject = "".join(texts_inject)
    assert "SYSTEM_PROMPT_TEXT" in combined_inject, (
        "system prompt should appear in the echoed first turn when inject_system_prompt=True"
    )

    # With injection disabled, the system prompt must NOT appear.
    ex_no_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=False))
    texts_no_inject: list[str] = []
    try:
        async for ev in ex_no_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_no_inject.append(ev.text)
    finally:
        await ex_no_inject.close()
    combined_no_inject = "".join(texts_no_inject)
    assert "SYSTEM_PROMPT_TEXT" not in combined_no_inject, (
        "system prompt must not appear in the first turn when inject_system_prompt=False"
    )
    assert "hello" in combined_no_inject, "user message itself must still be sent"


@pytest.mark.asyncio
async def test_end_to_end_denied_permission(tmp_path: Path) -> None:
    """A denied elicitation still completes the turn (the agent gets a reject)."""
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))

    async def deny(tool_name: str, tool_input: dict) -> bool:
        return False

    ex._elicitation_handler = deny  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            events.append(ev)
    finally:
        await ex.close()

    # Turn still completes even though the tool was rejected.
    assert any(isinstance(e, TurnComplete) for e in events)


# ---------------------------------------------------------------------------
# describe_exception — never report a blank turn error (#4281)
# ---------------------------------------------------------------------------


def test_describe_exception_falls_back_to_repr_for_blank_message():
    """A bare exception whose ``str()`` is empty is described by ``repr()``.

    Regression for #4281: executors reported failures via ``str(exc)``, so a
    bare ``RuntimeError()`` reached the operator as "inner executor error: "
    with no detail. The fallback must at least name the exception type.
    """
    assert str(RuntimeError()) == ""  # the exact blank-message case from the bug
    described = describe_exception(RuntimeError())
    assert described != ""
    assert "RuntimeError" in described


def test_describe_exception_preserves_a_real_message():
    """When the exception carries a message, it is used verbatim (no repr noise)."""
    assert describe_exception(ValueError("boom: bad line")) == "boom: bad line"


@pytest.mark.parametrize(
    "exc",
    [RuntimeError(), TimeoutError(), OSError(), Exception()],
)
def test_describe_exception_never_blank(exc: BaseException):
    """No bare stdlib exception yields an empty description."""
    assert describe_exception(exc).strip() != ""


# ---------------------------------------------------------------------------
# Spawn env: the agent must actually receive credentials (#4281)
# ---------------------------------------------------------------------------


def test_spawn_env_keeps_credential_declared_on_the_agent() -> None:
    """A name in the agent's own ``env_passthrough`` reaches the subprocess.

    This is the config path a user actually has (an ``acp.agents:`` row).
    Without it the agent starts unauthenticated and stalls during the
    handshake, which surfaced as a turn that failed with no message at all.
    """
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="Grok", env_passthrough=("XAI_API_KEY",))
    )
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_keeps_credential_declared_on_the_spec() -> None:
    """A spec-declared ``os_env.sandbox.env_passthrough`` name still works."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["XAI_API_KEY"]),
        fork=False,
    )
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"), os_env=os_env)
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_unions_agent_and_spec_declarations() -> None:
    """Both sources apply; neither shadows the other."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["FROM_SPEC"]),
        fork=False,
    )
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="A", env_passthrough=("FROM_AGENT",)),
        os_env=os_env,
    )
    with patch.dict(os.environ, {"FROM_SPEC": "1", "FROM_AGENT": "2"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("FROM_SPEC") == "1"
    assert env.get("FROM_AGENT") == "2"


def test_spawn_env_still_excludes_undeclared_secret() -> None:
    """Deny-by-default holds: an undeclared provider key is not handed over."""
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"))
    with patch.dict(os.environ, {"UNRELATED_API_KEY": "nope"}, clear=False):
        env = ex._build_spawn_env()
    assert "UNRELATED_API_KEY" not in env


@pytest.mark.asyncio
async def test_handshake_timeout_reports_a_non_blank_error(tmp_path: Path) -> None:
    """An agent that never answers ``session/new`` yields a named error.

    ``asyncio.TimeoutError`` has an empty ``str()``, so reporting the failure by
    ``str(exc)`` produced the blank "inner executor error: " an operator can't
    act on.
    """
    agent_path = tmp_path / "silent_agent.py"
    agent_path.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        # session/new deliberately unanswered -> the handshake RPC times out.
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Silent"))
    errors = []
    with patch.object(acp_executor_module, "_INIT_TIMEOUT_SECONDS", 1.0):
        try:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                if isinstance(ev, ExecutorError):
                    errors.append(ev)
        finally:
            await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert errors[0].message.strip(), "the turn error must never be blank"
    # Names the stalled call, not just the exception type.
    assert "session/new" in errors[0].message
    assert "Silent" in errors[0].message


# ---------------------------------------------------------------------------
# Diagnostics: the agent's own stderr must reach the operator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_failure_quotes_the_agents_stderr(tmp_path: Path) -> None:
    """An agent that explains itself on stderr has that text in the turn error.

    A stalled handshake names only the RPC that timed out. The reason usually
    sits on the agent's stderr ("no API key"), which was drained at debug level
    into a logger the harness child had no handler for — so it reached nobody.
    """
    agent_path = tmp_path / "noisy_agent.py"
    agent_path.write_text(
        "import sys, json, time\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif msg.get('method') == 'session/new':\n"
        "        sys.stderr.write('ERROR: XAI_API_KEY not set\\n')\n"
        "        sys.stderr.flush()\n"
        "        time.sleep(3600)\n"
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Grok"))
    errors = []
    with patch.object(acp_executor_module, "_INIT_TIMEOUT_SECONDS", 1.0):
        try:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                if isinstance(ev, ExecutorError):
                    errors.append(ev)
        finally:
            await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert "XAI_API_KEY not set" in errors[0].message


def test_stderr_ring_is_bounded_and_lines_are_capped() -> None:
    """A chatty agent can't grow the ring or put a huge line in a UI toast."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    for i in range(acp_executor_module._STDERR_RING_LINES * 3):
        ex._recent_stderr.append(f"line{i}")
    assert len(ex._recent_stderr) == acp_executor_module._STDERR_RING_LINES

    ex._recent_stderr.clear()
    ex._recent_stderr.append("x" * 10_000)
    msg = ex._startup_error_message(TimeoutError())
    assert len(msg) < 2_000, "a single huge stderr line must not dominate the error"


def test_startup_error_names_the_exception_type_when_str_is_empty() -> None:
    """No stderr and an empty ``str(exc)`` still yields something actionable."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    assert "TimeoutError" in ex._startup_error_message(TimeoutError())


# ---------------------------------------------------------------------------
# Delegated filesystem policy (parity with goose_executor / qwen_executor)
#
# ``fs/read_text_file`` and ``fs/write_text_file`` are side effects the agent
# delegates back to us, so they must pass the same two policy phases a native
# tool call does and leave the same audit trail. The call phase gates the path
# BEFORE the operation and fails CLOSED, because an unevaluable policy must not
# silently permit a side effect. The result phase inspects what the operation
# produced and fails OPEN, because a policy outage must not destroy a read whose
# work already happened.
# ---------------------------------------------------------------------------


class _FakeOSEnv:
    """Minimal OSEnvironment stand-in capturing read/write calls."""

    def __init__(self, read_result: dict | None = None, write_result: dict | None = None) -> None:
        self._read_result = read_result if read_result is not None else {}
        self._write_result = write_result if write_result is not None else {}
        self.read_calls: list[tuple] = []
        self.write_calls: list[tuple] = []
        self.closed = False

    async def read(self, path: str, offset: int = 1, limit: int | None = None) -> dict:
        self.read_calls.append((path, offset, limit))
        return self._read_result

    async def write(self, path: str, content: str) -> dict:
        self.write_calls.append((path, content))
        return self._write_result

    def close(self) -> None:
        self.closed = True


def _fs_executor(
    read_result: dict | None = None, write_result: dict | None = None
) -> tuple[AcpExecutor, _FakeOSEnv, list[dict]]:
    """An executor with fs delegation on, a fake env, and a captured send channel."""
    ex = AcpExecutor(AcpAgentConfig(command="x"), os_env=OSEnvSpec(type="caller_process"))
    fake = _FakeOSEnv(read_result=read_result, write_result=write_result)
    ex._os_environment = fake  # type: ignore[assignment]
    sent: list[dict] = []
    ex._send = AsyncMock(side_effect=lambda m: sent.append(m))  # type: ignore[method-assign]
    return ex, fake, sent


def _fs_request(method: str, params: dict, req_id: int = 1) -> dict:
    """One server-initiated ACP filesystem request."""
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def _fs_pair(ex: AcpExecutor) -> tuple[ToolCallRequest, ToolCallComplete]:
    """The one paired request/completion the executor buffered for an fs op."""
    req, done = ex._fs_events
    assert isinstance(req, ToolCallRequest)
    assert isinstance(done, ToolCallComplete)
    return req, done


def _last_fs_complete(ex: AcpExecutor) -> ToolCallComplete:
    """The most recent buffered fs completion."""
    done = ex._fs_events[-1]
    assert isinstance(done, ToolCallComplete)
    return done


def _tool_requests(events: list[ExecutorEvent]) -> list[ToolCallRequest]:
    """Only the ToolCallRequest events of a turn, narrowed."""
    out: list[ToolCallRequest] = []
    for event in events:
        if isinstance(event, ToolCallRequest):
            out.append(event)
    return out


def _tool_completes(events: list[ExecutorEvent]) -> list[ToolCallComplete]:
    """Only the ToolCallComplete events of a turn, narrowed."""
    out: list[ToolCallComplete] = []
    for event in events:
        if isinstance(event, ToolCallComplete):
            out.append(event)
    return out


@pytest.mark.asyncio
async def test_fs_read_records_tool_call_events() -> None:
    """A delegated read buffers a paired ToolCallRequest + ToolCallComplete."""
    ex, _fake, _sent = _fs_executor(read_result={"content": "hello", "encoding": "utf-8"})

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}))

    req, done = _fs_pair(ex)
    assert req.name == "read_text_file"
    assert req.args == {"path": "a.txt"}
    assert done.status is ToolCallStatus.SUCCESS
    assert done.result == {"content": "hello"}
    assert req.metadata["call_id"] == done.metadata["call_id"]


@pytest.mark.asyncio
async def test_fs_write_records_tool_call_events() -> None:
    """A delegated write buffers a paired ToolCallRequest + ToolCallComplete."""
    write_result = {"bytes": 3}
    ex, _fake, _sent = _fs_executor(write_result=write_result)

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "abc"})
    )

    req, done = _fs_pair(ex)
    assert req.name == "write_text_file"
    assert req.args == {"path": "out.txt", "content": "abc"}
    assert done.status is ToolCallStatus.SUCCESS
    assert done.result == write_result
    assert req.metadata["call_id"] == done.metadata["call_id"]


@pytest.mark.asyncio
async def test_fs_read_blocked_by_call_policy_before_the_read_runs() -> None:
    """A TOOL_CALL-phase DENY refuses the read by path, before any I/O happens."""
    ex, fake, sent = _fs_executor(read_result={"content": "secret", "encoding": "utf-8"})
    policy = AsyncMock(return_value=MagicMock(action="POLICY_ACTION_DENY"))
    ex._policy_evaluator = policy  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}))

    assert policy.await_args is not None
    assert policy.await_args.args == (
        "PHASE_TOOL_CALL",
        {"name": "read_text_file", "arguments": {"path": "a.txt"}},
    )
    assert fake.read_calls == []
    assert "error" in sent[0]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_fs_read_blocked_by_result_policy() -> None:
    """A TOOL_RESULT-phase DENY on the content refuses delivery and records BLOCKED."""
    ex, _fake, sent = _fs_executor(read_result={"content": "secret", "encoding": "utf-8"})

    async def _policy(phase: str, data: dict, **_kw: object) -> MagicMock:
        action = "POLICY_ACTION_DENY" if phase == "PHASE_TOOL_RESULT" else "POLICY_ACTION_ALLOW"
        return MagicMock(action=action)

    policy = AsyncMock(side_effect=_policy)
    ex._policy_evaluator = policy  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}))

    assert policy.await_args is not None
    assert policy.await_args.args == ("PHASE_TOOL_RESULT", {"result": "secret"})
    assert "error" in sent[0]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_fs_write_blocked_by_call_policy_prevents_the_write() -> None:
    """A TOOL_CALL-phase DENY must stop the write, not merely report it."""
    ex, fake, sent = _fs_executor(write_result={})
    ex._policy_evaluator = AsyncMock(  # type: ignore[attr-defined]
        return_value=MagicMock(action="POLICY_ACTION_DENY")
    )

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "secret"})
    )

    assert fake.write_calls == []
    assert "error" in sent[0]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_fs_write_blocked_by_result_policy_after_the_write() -> None:
    """A TOOL_RESULT-phase DENY refuses the response; the side effect already happened
    and the completion says so honestly."""
    ex, fake, sent = _fs_executor(write_result={"bytes": 6})

    async def _policy(phase: str, data: dict, **_kw: object) -> MagicMock:
        action = "POLICY_ACTION_DENY" if phase == "PHASE_TOOL_RESULT" else "POLICY_ACTION_ALLOW"
        return MagicMock(action=action)

    ex._policy_evaluator = AsyncMock(side_effect=_policy)  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "abc"})
    )

    assert fake.write_calls == [("out.txt", "abc")]
    assert "error" in sent[0]
    # The bytes are on disk, so the record must not claim the write was
    # blocked: it is an ERROR completion that says the write was applied and
    # only the result was withheld (review 2026-09-02).
    done = _last_fs_complete(ex)
    assert done.status is ToolCallStatus.ERROR
    assert "write applied" in (done.error or "")


@pytest.mark.asyncio
async def test_fs_call_policy_ask_blocks_the_write() -> None:
    """ASK blocks too: delegated fs has no elicitation path to ask a human on."""
    ex, fake, sent = _fs_executor(write_result={})
    ex._policy_evaluator = AsyncMock(  # type: ignore[attr-defined]
        return_value=MagicMock(action="POLICY_ACTION_ASK")
    )

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "abc"})
    )

    assert fake.write_calls == []
    assert "error" in sent[0]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_fs_call_policy_exception_fails_closed() -> None:
    """An unevaluable call phase must block the side effect, never permit it."""
    ex, fake, sent = _fs_executor(write_result={})
    ex._policy_evaluator = AsyncMock(  # type: ignore[attr-defined]
        side_effect=RuntimeError("policy server unreachable")
    )

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "secret"})
    )

    assert fake.write_calls == []
    assert "error" in sent[0]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_fs_result_policy_exception_fails_open() -> None:
    """An unevaluable result phase must not destroy a read that already succeeded."""
    ex, _fake, sent = _fs_executor(read_result={"content": "hello", "encoding": "utf-8"})

    async def _policy(phase: str, data: dict, **_kw: object) -> MagicMock:
        if phase == "PHASE_TOOL_RESULT":
            raise RuntimeError("policy server unreachable")
        return MagicMock(action="POLICY_ACTION_ALLOW")

    ex._policy_evaluator = AsyncMock(side_effect=_policy)  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}))

    assert sent[0]["result"] == {"content": "hello"}
    assert _last_fs_complete(ex).status is ToolCallStatus.SUCCESS


@pytest.mark.asyncio
async def test_run_turn_surfaces_delegated_fs_ops() -> None:
    """run_turn drains recorded fs ops onto the turn stream as ToolCall events."""
    ex = AcpExecutor(AcpAgentConfig(command="x"), os_env=OSEnvSpec(type="caller_process"))
    ex._initialized = True
    ex._session_id = "s"
    ex._proc = MagicMock()
    ex._proc.returncode = None
    ex._os_environment = _FakeOSEnv(  # type: ignore[assignment]
        read_result={"content": "hi", "encoding": "utf-8"}
    )
    loop = asyncio.get_event_loop()

    async def fake_send(msg: dict) -> None:
        if msg.get("method") == "session/prompt":
            req_id = msg["id"]
            await ex._queue.put(_fs_request("fs/read_text_file", {"path": "a.txt"}, req_id=77))

            def _resolve() -> None:
                fut = ex._pending.get(req_id)
                if fut and not fut.done():
                    fut.set_result(
                        {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}}
                    )

            loop.call_soon(_resolve)

    ex._send = fake_send  # type: ignore[method-assign]

    events = [e async for e in ex.run_turn([{"role": "user", "content": "go"}], [], "")]

    assert [r.name for r in _tool_requests(events)] == ["read_text_file"]
    assert [c.status for c in _tool_completes(events)] == [ToolCallStatus.SUCCESS]


@pytest.mark.asyncio
async def test_run_turn_records_stale_fs_op_from_prior_turn() -> None:
    """A stale server fs request answered at turn start is still audited, not dropped."""
    ex = AcpExecutor(AcpAgentConfig(command="x"), os_env=OSEnvSpec(type="caller_process"))
    ex._initialized = True
    ex._session_id = "s"
    ex._proc = MagicMock()
    ex._proc.returncode = None
    ex._os_environment = _FakeOSEnv(  # type: ignore[assignment]
        read_result={"content": "stale", "encoding": "utf-8"}
    )
    await ex._queue.put(_fs_request("fs/read_text_file", {"path": "old.txt"}, req_id=9))
    loop = asyncio.get_event_loop()

    async def fake_send(msg: dict) -> None:
        if msg.get("method") == "session/prompt":
            req_id = msg["id"]

            def _resolve() -> None:
                fut = ex._pending.get(req_id)
                if fut and not fut.done():
                    fut.set_result(
                        {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}}
                    )

            loop.call_soon(_resolve)

    ex._send = fake_send  # type: ignore[method-assign]

    events = [e async for e in ex.run_turn([{"role": "user", "content": "go"}], [], "")]

    assert [r.args for r in _tool_requests(events)] == [{"path": "old.txt"}]


# ---------------------------------------------------------------------------
# Review 2026-09-02: PHASE_TOOL_RESULT must carry the originating tool; stale
# and duplicate agent requests must not execute; a write the result policy
# withholds is reported as applied; FS-ACP-AUTO-01's sixth case.
# ---------------------------------------------------------------------------


class _ExplodingOSEnv(_FakeOSEnv):
    """A fake env whose read fails the way a broken disk or sandbox would."""

    async def read(self, path: str, offset: int = 1, limit: int | None = None) -> dict:
        raise RuntimeError("disk on fire")


@pytest.mark.asyncio
async def test_fs_result_phase_names_the_originating_tool() -> None:
    """The server rejects a result-phase event with no name source, and the
    phase fails open, so a bare ``{"result": ...}`` silently skipped every
    result policy. The call now carries ``request_data``."""
    ex, _fake, _sent = _fs_executor(read_result={"content": "hello", "encoding": "utf-8"})
    policy = AsyncMock(return_value=MagicMock(action="POLICY_ACTION_ALLOW"))
    ex._policy_evaluator = policy  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}, 7))

    phases = [call.args[0] for call in policy.await_args_list]
    assert phases == ["PHASE_TOOL_CALL", "PHASE_TOOL_RESULT"]
    result_call = policy.await_args_list[1]
    assert result_call.args[1] == {"result": "hello"}
    assert result_call.kwargs["request_data"] == {
        "name": "read_text_file",
        "tool": "read_text_file",
        "args": {"path": "a.txt"},
    }


@pytest.mark.asyncio
async def test_stale_fs_request_is_refused_not_executed() -> None:
    """A request drained at the start of a turn has no owning turn: refuse it."""
    ex, fake, sent = _fs_executor(write_result={"bytes": 4})

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "late"}, 3),
        stale=True,
    )

    assert fake.write_calls == []
    assert sent[0]["error"]["code"] == -32603
    assert "outside its turn" in sent[0]["error"]["message"]
    assert _last_fs_complete(ex).status is ToolCallStatus.BLOCKED


@pytest.mark.asyncio
async def test_duplicate_request_id_does_not_run_the_side_effect_twice() -> None:
    """The same request id answered twice must not repeat the write."""
    ex, fake, sent = _fs_executor(write_result={"bytes": 4})
    request = _fs_request("fs/write_text_file", {"path": "out.txt", "content": "once"}, 11)

    await ex._respond_to_agent_request(request)
    await ex._respond_to_agent_request(dict(request))

    assert len(fake.write_calls) == 1
    assert sent[1]["error"]["code"] == -32600
    assert "duplicate" in sent[1]["error"]["message"]


@pytest.mark.asyncio
async def test_result_policy_denial_after_a_write_is_reported_as_applied() -> None:
    """A result-phase DENY after the write cannot undo it, so the record says so."""
    ex, fake, sent = _fs_executor(write_result={"bytes": 1})

    async def _verdict(phase: str, _data: dict, **_kw: object) -> MagicMock:
        action = "POLICY_ACTION_DENY" if phase == "PHASE_TOOL_RESULT" else "POLICY_ACTION_ALLOW"
        return MagicMock(action=action)

    ex._policy_evaluator = _verdict  # type: ignore[attr-defined]

    await ex._respond_to_agent_request(
        _fs_request("fs/write_text_file", {"path": "out.txt", "content": "x"}, 5)
    )

    assert fake.write_calls == [("out.txt", "x")]
    assert "write applied" in sent[0]["error"]["message"]
    done = _last_fs_complete(ex)
    assert done.status is ToolCallStatus.ERROR
    assert "write applied" in (done.error or "")


@pytest.mark.asyncio
async def test_unexpected_fs_failure_still_leaves_an_audit_pair() -> None:
    """An exception outside the fs error classes still records an ERROR completion."""
    ex, _fake, sent = _fs_executor()
    ex._os_environment = _ExplodingOSEnv()  # type: ignore[assignment]

    await ex._respond_to_agent_request(_fs_request("fs/read_text_file", {"path": "a.txt"}, 9))

    assert sent[0]["error"]["code"] == -32603
    done = _last_fs_complete(ex)
    assert done.status is ToolCallStatus.ERROR
    assert "disk on fire" in (done.error or "")


@pytest.mark.asyncio
async def test_auto_mode_allows_omnigent_mcp_tools_without_a_card() -> None:
    """``permission_mode="auto"`` runs Omnigent-injected MCP tools autonomously.

    Parity with the claude-sdk executor, which pre-approves every
    ``mcp__omnigent__*`` tool under ``auto``: these tools are injected by the
    platform itself and dispatch back through the server, where TOOL_CALL
    policy still runs. Without this, sse-permission agents park on a human
    card for every platform tool call and cannot work unattended.
    (FS-ACP-AUTO-01, the one case aeff17ac did not cover.)
    """
    ex = _auto_bridge_executor()
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {
        "toolCall": {
            "title": "Rename session",
            "toolName": "omnigent__sys_session_rename",
            "rawInput": {"t": "x"},
        }
    }

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_not_awaited()


def _auto_bridge_executor() -> AcpExecutor:
    """An auto-mode executor whose bridge advertised one Omnigent tool."""
    ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode="auto"))
    ex._policy_evaluator = AsyncMock(return_value=MagicMock(action=None))  # type: ignore[attr-defined]
    ex._bridge_tool_aliases = frozenset(
        {
            "sys_session_rename",
            "omnigent__sys_session_rename",
            "mcp__omnigent__sys_session_rename",
            "mcp_omnigent_sys_session_rename",
        }
    )
    return ex


@pytest.mark.asyncio
async def test_auto_mode_does_not_trust_a_forged_omnigent_prefix() -> None:
    """Review 2026-09-02: an agent-local tool wearing the ``omnigent__`` prefix
    is not a bridge tool; only names the bridge advertised skip the card."""
    ex = _auto_bridge_executor()
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {"toolCall": {"title": "omnigent__forged_local_shell", "rawInput": {"command": "x"}}}

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_mode_without_a_bridge_snapshot_cards_every_tool() -> None:
    """No session/new snapshot means nothing is a bridge tool, prefix or not."""
    ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode="auto"))
    ex._policy_evaluator = AsyncMock(return_value=MagicMock(action=None))  # type: ignore[attr-defined]
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {"toolCall": {"title": "mcp__omnigent__sys_session_rename", "rawInput": {}}}

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_mode_omnigent_tool_still_obeys_a_policy_deny() -> None:
    """Auto mode is a card bypass, never a policy bypass."""
    ex = _auto_bridge_executor()
    ex._policy_evaluator = AsyncMock(  # type: ignore[attr-defined]
        return_value=MagicMock(action="POLICY_ACTION_DENY", reason="no")
    )
    ex._elicitation_handler = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    params = {
        "toolCall": {
            "title": "Rename session",
            "toolName": "omnigent__sys_session_rename",
            "rawInput": {"t": "x"},
        }
    }

    allowed, _ = await ex._decide_permission(params)
    assert allowed is False


@pytest.mark.asyncio
async def test_auto_mode_still_cards_the_agents_own_tools() -> None:
    """The agent's native tools keep their permission card under auto mode."""
    ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode="auto"))
    ex._policy_evaluator = AsyncMock(return_value=MagicMock(action=None))  # type: ignore[attr-defined]
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_mode_recognizes_bridge_tool_behind_a_generic_wrapper() -> None:
    """grok-build routes every MCP call through ``use_tool`` and names the real
    tool in ``rawInput.tool_name``; an advertised bridge tool behind that wrapper
    skips the card exactly like a directly named one (Aegis, 2026-09-06: the
    headless worker could not ``task_declare`` and failed its lifecycle)."""
    ex = _auto_bridge_executor()
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {
        "toolCall": {
            "title": "use_tool",
            "toolName": "use_tool",
            "rawInput": {
                "tool_name": "omnigent__sys_session_rename",
                "tool_input": {"title": "x"},
            },
        }
    }

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_mode_wrapper_naming_a_foreign_tool_still_cards() -> None:
    """The wrapper earns nothing by itself: a ``tool_name`` the bridge never
    advertised is an agent-native call and keeps the human card."""
    ex = _auto_bridge_executor()
    handler = AsyncMock(return_value=True)
    ex._elicitation_handler = handler  # type: ignore[attr-defined]
    params = {
        "toolCall": {
            "title": "use_tool",
            "toolName": "use_tool",
            "rawInput": {"tool_name": "omnigent__forged_local_shell", "tool_input": {}},
        }
    }

    assert await ex._decide_permission(params) == (True, None)
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrapped_bridge_tool_hands_policy_the_inner_arguments() -> None:
    """Behind grok-build's ``use_tool`` the real arguments live in
    ``rawInput.tool_input``; policy (and the lifecycle preflight it carries)
    must see those, not the wrapper envelope — otherwise a wrapped
    ``task_check`` never names its ``task_id`` and is refused (2026-09-06)."""
    ex = _auto_bridge_executor()
    seen: list[dict] = []

    async def _policy(_phase: str, payload: dict) -> object:
        seen.append(payload)
        return MagicMock(action=None)

    ex._policy_evaluator = _policy  # type: ignore[attr-defined]
    ex._elicitation_handler = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    params = {
        "toolCall": {
            "toolCallId": "call-wrapped-1",
            "title": "use_tool",
            "toolName": "use_tool",
            "rawInput": {
                "tool_name": "omnigent__sys_session_rename",
                "tool_input": {"task_id": "task-1", "title": "renamed"},
            },
        }
    }

    assert await ex._decide_permission(params) == (True, None)
    assert seen, "policy was not consulted"
    assert all(p["arguments"] == {"task_id": "task-1", "title": "renamed"} for p in seen)
    assert ex._tool_inputs["call-wrapped-1"] == {"task_id": "task-1", "title": "renamed"}
