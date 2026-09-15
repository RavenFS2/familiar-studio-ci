"""A policy refusal an ACP agent gives up on is a result, not a harness crash.

Live evidence (WSL host, 2026-09-10): the ``grok`` worker's failed turns were
``ACP turn did not complete (stopReason=cancelled)`` three seconds after
``acp permission denied by policy: tool=shell`` — grok's own log shows it
receiving a cancel (``shell.cancel.received``) at that instant. grok 1.0.x
treats the ACP ``cancelled`` permission outcome literally and aborts the
prompt; the session then failed as a RuntimeError with no mention of the
refusal, and the autonomous lifecycle spent its repair rounds retrying into
the same wall. Separately, grok's prompt errors arrived as a bare
``Internal error`` because the cause (``402 Payment Required: Grok Build
usage balance exhausted``) lives in ``error.data.message``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from omnigent.inner import acp_executor as module
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ExecutorError, TurnComplete


def _executor() -> AcpExecutor:
    ex = AcpExecutor(AcpAgentConfig(command="unused"))
    ex._initialized = True
    ex._session_id = "test-session"
    ex._proc = MagicMock()
    ex._proc.returncode = None
    return ex


async def _run(ex: AcpExecutor, *, response: dict) -> list:
    async def send(message: dict) -> None:
        if message.get("method") != "session/prompt":
            return
        await ex._queue.put(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "partial output"},
                    }
                },
            }
        )
        ex._pending[message["id"]].set_result(response)

    ex._send = send
    return [event async for event in ex.run_turn([{"role": "user", "content": "go"}], [], "")]


class TestRefusalVocabulary:
    @pytest.mark.parametrize(
        "option",
        [
            {"optionId": "d", "name": "Deny", "kind": "deny"},
            {"optionId": "no", "name": "Decline this action", "kind": "custom"},
            {"optionId": "refuse_once", "name": "Refuse", "kind": None},
            {"optionId": "x", "name": "Reject", "kind": "reject_once"},
        ],
    )
    def test_refusing_options_are_recognised_whatever_the_agent_calls_them(
        self, option: dict
    ) -> None:
        """
        :param option: One permission option as an agent might offer it.
        """
        assert module._is_refusing_option(option)

    def test_allow_options_are_not_refusals(self) -> None:
        assert not module._is_refusing_option(
            {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"}
        )

    def test_deny_picks_the_agents_refusing_option_over_cancelling_the_turn(self) -> None:
        params = {
            "options": [
                {"optionId": "y", "name": "Allow", "kind": "allow_once"},
                {"optionId": "n", "name": "Deny", "kind": "deny"},
            ]
        }
        assert AcpExecutor._permission_outcome(params, allow=False) == {
            "outcome": {"outcome": "selected", "optionId": "n"}
        }

    def test_deny_still_cancels_when_the_agent_offers_no_way_to_refuse(self) -> None:
        params = {"options": [{"optionId": "y", "name": "Allow", "kind": "allow_once"}]}
        assert AcpExecutor._permission_outcome(params, allow=False) == {
            "outcome": {"outcome": "cancelled"}
        }


class TestDenialIsRemembered:
    @pytest.mark.asyncio
    async def test_decide_permission_records_the_tool_command_and_reason(self) -> None:
        ex = _executor()

        class _V:
            action = "POLICY_ACTION_DENY"
            reason = "High-blast-radius command needs approval: 'git fetch --all'"

        ex._policy_evaluator = AsyncMock(return_value=_V())
        params = {
            "toolCall": {
                "toolCallId": "c1",
                "title": "shell",
                "kind": "execute",
                "rawInput": {"command": "git fetch --all"},
            }
        }
        assert await ex._decide_permission(params) == (False, None)
        assert ex._last_policy_denial == {
            "tool": "shell",
            "command": "git fetch --all",
            "reason": "High-blast-radius command needs approval: 'git fetch --all'",
        }

    @pytest.mark.asyncio
    async def test_a_new_prompt_forgets_the_previous_refusal(self) -> None:
        ex = _executor()
        ex._last_policy_denial = {"tool": "shell", "command": "x", "reason": ""}
        events = await _run(ex, response={"result": {"stopReason": "end_turn"}})
        assert isinstance(events[-1], TurnComplete)
        assert ex._last_policy_denial is None


class TestCancelledAfterRefusal:
    @pytest.mark.asyncio
    async def test_the_turn_completes_with_the_refusal_named(self) -> None:
        """The orchestrator gets a result it can act on, not a crash to retry."""
        ex = _executor()
        original_send = None

        async def send(message: dict) -> None:
            if message.get("method") != "session/prompt":
                return
            # The agent asks, is refused, then gives up on the turn.
            ex._last_policy_denial = {
                "tool": "shell",
                "command": "git fetch --all",
                "reason": "outward command refused in headless mode",
            }
            await ex._queue.put(
                {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Fetching first…"},
                        }
                    },
                }
            )
            ex._pending[message["id"]].set_result(
                {"result": {"stopReason": "cancelled", "usage": {"inputTokens": 5}}}
            )

        del original_send
        ex._send = send
        events = [
            event async for event in ex.run_turn([{"role": "user", "content": "go"}], [], "")
        ]

        assert not any(isinstance(event, ExecutorError) for event in events)
        done = events[-1]
        assert isinstance(done, TurnComplete)
        assert done.response is not None
        assert done.response.startswith("Fetching first…")
        assert "refused by policy" in done.response
        assert "shell `git fetch --all`" in done.response
        assert "outward command refused in headless mode" in done.response
        assert done.usage == {"input_tokens": 5}

    @pytest.mark.asyncio
    async def test_a_cancel_nobody_explains_is_still_an_error(self) -> None:
        ex = _executor()
        events = await _run(ex, response={"result": {"stopReason": "cancelled"}})
        assert isinstance(events[-1], ExecutorError)
        assert "stopReason=cancelled" in events[-1].message


class TestProviderErrorsKeepTheirCause:
    def test_data_message_is_appended_to_the_generic_message(self) -> None:
        error = {
            "code": -32603,
            "message": "Internal error",
            "data": {
                "message": "API error (status 402 Payment Required): Grok Build usage "
                "balance exhausted",
                "http_status": 402,
            },
        }
        rendered = module._acp_error_message(error)
        assert rendered == (
            "Internal error: API error (status 402 Payment Required): Grok Build usage "
            "balance exhausted"
        )
        assert module._is_terminal_provider_error(rendered)

    def test_string_data_and_status_are_kept(self) -> None:
        assert (
            module._acp_error_message({"message": "Internal error", "data": "upstream timeout"})
            == "Internal error: upstream timeout"
        )
        assert (
            module._acp_error_message(
                {"message": "boom", "data": {"detail": "rate limited", "status": 429}}
            )
            == "boom: rate limited (http 429)"
        )
        assert module._acp_error_message("garbage") == "Unknown ACP error"

    @pytest.mark.parametrize(
        ("message", "terminal"),
        [
            ("Internal error: API error (status 402 Payment Required): balance exhausted", True),
            ("ACP session/new failed: Authentication required", True),
            ("Internal error: upstream timeout", False),
            ("Session not found", False),
        ],
    )
    def test_billing_and_auth_are_terminal_others_retryable(
        self, message: str, terminal: bool
    ) -> None:
        """
        :param message: A rendered ACP error.
        :param terminal: Whether retrying the same prompt cannot help.
        """
        assert module._is_terminal_provider_error(message) is terminal

    @pytest.mark.asyncio
    async def test_a_402_prompt_error_is_surfaced_whole_and_not_retried(self) -> None:
        ex = _executor()
        events = await _run(
            ex,
            response={
                "error": {
                    "code": -32603,
                    "message": "Internal error",
                    "data": {
                        "message": "API error (status 402 Payment Required): Grok Build "
                        "usage balance exhausted",
                        "http_status": 402,
                    },
                }
            },
        )
        error = events[-1]
        assert isinstance(error, ExecutorError)
        assert "Grok Build usage balance exhausted" in error.message
        assert error.retryable is False

    @pytest.mark.asyncio
    async def test_a_transient_prompt_error_stays_retryable(self) -> None:
        ex = _executor()
        events = await _run(ex, response={"error": {"code": -32603, "message": "Internal error"}})
        error = events[-1]
        assert isinstance(error, ExecutorError)
        assert error.message == "Internal error"
        assert error.retryable is True


def test_command_preview_and_note_shape() -> None:
    assert module._command_preview({"command": "  pytest -q  "}) == "pytest -q"
    assert module._command_preview({"commands": ["git", "status"]}) == "git status"
    assert module._command_preview({"path": "a"}) == ""
    note = module._policy_refusal_note({"tool": "shell", "command": "rm -rf build", "reason": ""})
    assert note.startswith(
        "\n\n[omnigent] The agent ended this turn after a tool call was refused"
    )
    assert "shell `rm -rf build`" in note
    assert "Re-dispatch" in note
