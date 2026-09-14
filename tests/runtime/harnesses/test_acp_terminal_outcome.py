"""ACP wire outcomes must survive the real adapter/scaffold terminal path."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "local_interrupt", "terminal_type"),
    [
        ("end_turn", False, "response.completed"),
        ("cancelled", False, "response.failed"),
        ("refusal", False, "response.failed"),
        ("max_tokens", False, "response.failed"),
        ("cancelled", True, "response.cancelled"),
    ],
)
async def test_acp_partial_output_preserves_terminal_outcome_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_reason: str,
    local_interrupt: bool,
    terminal_type: str,
) -> None:
    # Only process transport is replaced. The actual ACP prompt future,
    # notification decoder, ExecutorAdapter and HTTP/SSE scaffold all run.
    executor = AcpExecutor(AcpAgentConfig(command="unused-acp-fixture", omnigent_mcp=False))
    executor._initialized = True
    executor._session_id = "acp-wire-session"
    executor._proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]
    sent: list[dict[str, Any]] = []
    side_effect = tmp_path / "fixture-prompt-effects.txt"

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message.get("method") != "session/prompt":
            return
        # A simulated native side effect occurred before the terminal result.
        # Replaying the prompt would append a second line and fail the test.
        with side_effect.open("a", encoding="utf-8") as output:
            output.write("effect\n")
        await executor._queue.put(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "acp-wire-session",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "partial council analysis"},
                    },
                },
            }
        )
        if local_interrupt:
            assert await executor.interrupt_session("acp-wire-session")
        executor._pending[message["id"]].set_result(
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {
                    "stopReason": stop_reason,
                    "usage": {"inputTokens": 11, "outputTokens": 7, "totalTokens": 18},
                },
            }
        )

    async def close() -> None:
        # The transport is in memory; do not invoke process-tree cleanup on it.
        executor._proc = None

    monkeypatch.setattr(executor, "_send", send)
    monkeypatch.setattr(executor, "close", close)
    adapter = ExecutorAdapter(lambda: executor, session_key="acp-wire-session")
    app = adapter.build()
    app.state.conversation_id = "acp-wire-session"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://harness"
        ) as client:
            # The first error loads provider exception classifiers lazily.
            async with asyncio.timeout(15):
                response = await client.post(
                    "/v1/sessions/acp-wire-session/events",
                    json={"type": "message", "role": "user", "model": "qa", "content": "go"},
                )
        assert response.status_code == 200, response.text
        events = [
            json.loads(line.removeprefix("data: "))
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        terminal = [
            event
            for event in events
            if event.get("type") in {"response.completed", "response.failed", "response.cancelled"}
        ]
        assert [event["type"] for event in terminal] == [terminal_type]
        assert "partial council analysis" in response.text
        if not local_interrupt:
            assert terminal[0]["response"]["usage"]["input_tokens"] == 11
    finally:
        await adapter.on_shutdown()
    assert [message["method"] for message in sent].count("session/prompt") == 1
    assert side_effect.read_text(encoding="utf-8") == "effect\n"
