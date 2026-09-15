"""Cooldown enforcement at the actual harness invocation boundary."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.executor import ExecutorError, MockExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._provider_cooldown import ProviderCooldownError
from omnigent.runtime.harnesses._scaffold import HarnessApp, TurnContext
from omnigent.server.schemas import CreateResponseRequest, OutputTextDeltaEvent


class RefusingHarness(HarnessApp):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.failure: BaseException | None = RuntimeError("429 rate limit PRIVATE_DETAIL")

    async def run_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
        self.calls += 1
        if self.failure:
            raise self.failure
        ctx.emit(OutputTextDeltaEvent(type="response.output_text.delta", delta="quota report"))


def _ctx() -> TurnContext:
    return TurnContext("response-test", asyncio.Queue(), asyncio.Event())


def _request(session: str = "conversation-a") -> CreateResponseRequest:
    return CreateResponseRequest(model="test-agent", input="hello", conversation={"id": session})


@pytest.mark.asyncio
async def test_refusal_blocks_next_invocation_then_expiry_and_success_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RefusingHarness()
    with pytest.raises(ProviderCooldownError) as first:
        await app._guarded_run_turn(_request(), _ctx())
    detail = app._build_error_detail(first.value)
    assert detail.code == "provider_cooldown"
    assert detail.resets_at
    assert "PRIVATE_DETAIL" not in detail.message
    with pytest.raises(ProviderCooldownError) as blocked:
        await app._guarded_run_turn(_request(), _ctx())
    assert app.calls == 1
    assert app._build_error_detail(blocked.value).resets_at == detail.resets_at

    from omnigent.runtime.harnesses import _provider_cooldown

    future = _provider_cooldown.utc_now() + timedelta(seconds=301)
    monkeypatch.setattr(_provider_cooldown, "utc_now", lambda: future)
    app.failure = None
    await app._guarded_run_turn(_request(), _ctx())
    await app._guarded_run_turn(_request(), _ctx())
    assert app.calls == 3


@pytest.mark.asyncio
async def test_cooldown_is_per_conversation_and_harness_instance() -> None:
    app = RefusingHarness()
    with pytest.raises(ProviderCooldownError):
        await app._guarded_run_turn(_request(), _ctx())
    app.failure = None
    await app._guarded_run_turn(_request("other"), _ctx())
    other = RefusingHarness()
    other.failure = None
    await other._guarded_run_turn(_request(), _ctx())
    assert app.calls == 2
    assert other.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("context desync"), asyncio.CancelledError()])
async def test_unrelated_failure_and_cancellation_do_not_cool(failure: BaseException) -> None:
    app = RefusingHarness()
    app.failure = failure
    for _ in range(4):
        ctx = _ctx()
        with pytest.raises(type(failure)):
            await app._guarded_run_turn(_request(), ctx)
        assert ctx._reset_idle_watchdog is None
        assert ctx._event_queue.get_nowait() is None
    assert app.calls == 4


@pytest.mark.asyncio
async def test_real_executor_error_event_enters_cooldown_without_consuming_next_turn() -> None:
    executor = MockExecutor()
    executor.enqueue_events([ExecutorError(message="session limit resets 23:59 UTC")])
    executor.enqueue_response("Must remain queued.")
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    try:
        with pytest.raises(ProviderCooldownError) as first:
            await adapter._guarded_run_turn(_request(), _ctx())
        assert adapter._build_error_detail(first.value).code == "provider_cooldown"
        with pytest.raises(ProviderCooldownError):
            await adapter._guarded_run_turn(_request(), _ctx())
        assert len(executor._turns) == 1
    finally:
        await adapter.on_shutdown()


@pytest.mark.asyncio
async def test_typed_limit_code_and_retry_after_header_are_honored() -> None:
    class RateLimitError(OmnigentError):
        response = SimpleNamespace(headers={"retry-after": "30"})

    app = RefusingHarness()
    app.failure = RateLimitError("resource unavailable", code="rate_limit_exceeded")
    with pytest.raises(ProviderCooldownError) as caught:
        await app._guarded_run_turn(_request(), _ctx())
    detail = app._build_error_detail(caught.value)
    assert detail.code == "provider_cooldown"
    assert "EXPLICIT_RETRY_AT" in detail.message


@pytest.mark.asyncio
async def test_context_desync_with_quota_words_preserves_recovery_code() -> None:
    app = RefusingHarness()
    app.failure = OmnigentError("quota callback desync", code="runner_turn_context_desync")
    for _ in range(2):
        with pytest.raises(OmnigentError) as caught:
            await app._guarded_run_turn(_request(), _ctx())
        assert app._build_error_detail(caught.value).code == "runner_turn_context_desync"
    assert app.calls == 2


@pytest.mark.asyncio
async def test_stream_terminal_exposes_cooldown_code_and_reset_time() -> None:
    app = RefusingHarness()
    ctx = _ctx()
    task = asyncio.create_task(app._guarded_run_turn(_request(), ctx))
    with pytest.raises(ProviderCooldownError):
        await task
    terminal = await app._build_terminal_event(ctx, "test-agent", task, 1)
    assert terminal.type == "response.failed"
    error = terminal.response.error
    assert error is not None
    assert error.code == "provider_cooldown"
    assert error.resets_at
    assert error.cause and "LIMIT_WITHOUT_RETRY_AT" in error.cause
    assert "PRIVATE_DETAIL" not in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retry_after",
    ["999999999999999999999", "-999999999999999999999", "Fri, 31 Dec 9999 23:59:59 -0100"],
)
async def test_overflowing_retry_after_still_blocks_next_provider_invocation(
    retry_after: str,
) -> None:
    class RateLimitError(OmnigentError):
        response = SimpleNamespace(status_code=429, headers={"retry-after": retry_after})

    app = RefusingHarness()
    app.failure = RateLimitError("rate limit", code="rate_limit_exceeded")
    with pytest.raises(ProviderCooldownError) as refused:
        await app._guarded_run_turn(_request(), _ctx())
    assert "LIMIT_WITHOUT_RETRY_AT" in refused.value.reason_codes
    with pytest.raises(ProviderCooldownError) as blocked:
        await app._guarded_run_turn(_request(), _ctx())
    assert blocked.value.retry_at == refused.value.retry_at
    assert app.calls == 1
