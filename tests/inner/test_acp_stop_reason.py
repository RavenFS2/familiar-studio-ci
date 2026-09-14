"""ACP terminal reasons are outcomes, not unconditional successful completion."""

import asyncio
from unittest.mock import MagicMock

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ExecutorError, TextChunk, TurnCancelled, TurnComplete


def executor() -> AcpExecutor:
    ex = AcpExecutor(AcpAgentConfig(command="unused"))
    ex._initialized = True
    ex._session_id = "test-session"
    ex._proc = MagicMock()
    ex._proc.returncode = None
    return ex


async def prompt(ex, reason, *, interrupt=False, interrupt_fails=False):
    prompts = []

    async def send(message):
        if message.get("method") == "session/cancel":
            if interrupt_fails:
                raise OSError("cancel transport unavailable")
            return
        if message.get("method") != "session/prompt":
            return
        prompts.append(message["id"])
        if interrupt:
            assert await ex.interrupt_session("test-session") is not interrupt_fails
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
        result = {"usage": {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12}}
        if reason is not None:
            result["stopReason"] = reason
        ex._pending[message["id"]].set_result({"result": result})

    ex._send = send
    events = [event async for event in ex.run_turn([{"role": "user", "content": "go"}], [], "")]
    assert len(prompts) == 1
    assert (
        "".join(event.text for event in events if isinstance(event, TextChunk)) == "partial output"
    )
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["cancelled", "refusal", "max_tokens", "max_turn_requests", "future_reason", None, []],
)
async def test_unsuccessful_stop_reason_is_nonretryable_error_with_usage(reason):
    events = await prompt(executor(), reason)
    assert not any(isinstance(event, (TurnComplete, TurnCancelled)) for event in events)
    errors = [event for event in events if isinstance(event, ExecutorError)]
    assert len(errors) == 1
    assert errors[0].retryable is False
    assert "stopReason" in errors[0].message
    assert errors[0].usage == {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}


@pytest.mark.asyncio
async def test_end_turn_keeps_success_and_usage():
    events = await prompt(executor(), "end_turn")
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "partial output"
    assert events[-1].usage == {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}


@pytest.mark.asyncio
async def test_local_interrupt_is_cancelled_and_does_not_leak_to_next_prompt():
    ex = executor()
    first = await prompt(ex, "cancelled", interrupt=True)
    assert isinstance(first[-1], TurnCancelled)
    assert not any(isinstance(event, (TurnComplete, ExecutorError)) for event in first)
    second = await prompt(ex, "cancelled")
    assert isinstance(second[-1], ExecutorError)


@pytest.mark.asyncio
async def test_failed_local_interrupt_does_not_claim_user_cancellation():
    events = await prompt(executor(), "cancelled", interrupt=True, interrupt_fails=True)
    assert isinstance(events[-1], ExecutorError)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsettled", [False, True])
async def test_cancelled_response_waits_for_failed_interrupt_transport(unsettled):
    ex = executor()
    prompted, sending, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(msg):
        if msg.get("method") == "session/prompt":
            prompted.set()
        elif msg.get("method") == "session/cancel":
            assert ex._prompt_request_id is not None
            ex._pending[ex._prompt_request_id].set_result({"result": {"stopReason": "cancelled"}})
            await ex._queue.put({"method": "session/update", "params": {"update": {}}})
            sending.set()
            await release.wait()
            raise OSError("late transport failure")

    ex._send = send

    async def collect():
        return [event async for event in ex.run_turn([{"role": "user", "content": "go"}], [], "")]

    turn = asyncio.create_task(collect())
    await prompted.wait()
    cancel = asyncio.create_task(ex.interrupt_session("test-session"))
    await sending.wait()
    await asyncio.sleep(0.03)
    assert not turn.done()
    if unsettled:
        events = await asyncio.wait_for(turn, timeout=2)
        assert isinstance(events[-1], ExecutorError)
    release.set()
    assert await cancel is False
    events = await turn
    assert isinstance(events[-1], ExecutorError)
