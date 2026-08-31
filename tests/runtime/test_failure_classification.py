"""Tests for the failure classification registry: classify_failure and triage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from omnigent.llms.errors import LLMErrorDetail, PermanentLLMError, RetryableLLMError
from omnigent.runtime.failure_classification import (
    FailureNature,
    FailureRegistry,
    classify_failure,
)
from omnigent.server.schemas import PolicyDeniedEvent


@pytest.fixture()
def registry() -> FailureRegistry:
    """
    Fresh, empty registry for each test.

    :returns: A new :class:`FailureRegistry` with no recorded failures.
    """
    return FailureRegistry()


def _at(seconds: int) -> datetime:
    """
    Build a deterministic UTC timestamp offset from a fixed epoch.

    :param seconds: Offset in seconds from a fixed base instant, e.g. ``30``.
    :returns: A timezone-aware ``datetime`` used to make window-query tests
        deterministic without depending on wall-clock time.
    """
    return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)


# ── classify_failure: Transient ──────────────────────────────────────


def test_classify_retryable_llm_error_is_transient() -> None:
    """
    A RetryableLLMError (the repo's own transient-LLM-failure type, raised
    by omnigent.runtime.llm_retry.classify_llm_error for timeouts/connection
    errors/retryable HTTP statuses) must classify as Transient.
    """
    exc = RetryableLLMError(
        "LLM call failed (transient): connection reset",
        code="connection_error",
        detail=LLMErrorDetail(),
    )

    result = classify_failure("connection_error", exc, {})

    # Failure would mean a known-transient LLM error gets treated as an
    # agent/platform failure and loses its retry-worthiness in triage.
    assert result is FailureNature.TRANSIENT


def test_classify_httpx_timeout_is_transient() -> None:
    """
    A bare httpx.TimeoutException (before it's wrapped into a
    RetryableLLMError by classify_llm_error) must still classify as
    Transient — callers may hand classify_failure the raw exception.
    """
    exc = httpx.TimeoutException("timed out")

    result = classify_failure(None, exc, {})

    assert result is FailureNature.TRANSIENT


def test_classify_tool_timeout_error_is_transient() -> None:
    """
    The stdlib TimeoutError raised by
    omnigent.runtime.tool_retry.call_tool_with_timeout on a tool-call
    deadline must classify as Transient.
    """
    exc = TimeoutError("Tool execution timed out after 60s")

    result = classify_failure("timeout", exc, {})

    assert result is FailureNature.TRANSIENT


def test_classify_retryable_context_flag_is_transient() -> None:
    """
    context["retryable"]=True (mirroring ExecutorError.retryable from
    omnigent/inner/executor.py) is honored even with no exception object,
    e.g. a call site that only has the boolean flag to report.
    """
    result = classify_failure(None, None, {"retryable": True})

    assert result is FailureNature.TRANSIENT


def test_classify_504_error_code_is_transient() -> None:
    """
    "504" is part of RetryPolicy.retryable_status_codes' default tuple
    (429, 500, 502, 503, 504 — omnigent/spec/types.py) and must classify
    as Transient like its siblings, not fall through to Unknown.
    """
    result = classify_failure("504", None, {})

    assert result is FailureNature.TRANSIENT


# ── classify_failure: PlatformRefusal ────────────────────────────────


def test_classify_policy_denied_tool_status_is_platform_refusal() -> None:
    """
    ToolCallStatus.BLOCKED (omnigent/inner/executor.py) — the status
    stamped when policy evaluation blocks a tool call — must classify as
    PlatformRefusal, not as a generic agent/unknown failure.
    """
    result = classify_failure(
        None,
        None,
        {"tool_status": "blocked", "reason": "blocked by policy"},
    )

    # Failure would mean a real policy DENY (dev-d1's original blind spot)
    # is indistinguishable from the agent's own failure in triage.
    assert result is FailureNature.PLATFORM_REFUSAL


def test_classify_policy_action_deny_is_platform_refusal() -> None:
    """
    PolicyAction.DENY's own value (omnigent/spec/types.py) surfaced via
    context must classify as PlatformRefusal.
    """
    result = classify_failure(None, None, {"policy_action": "deny"})

    assert result is FailureNature.PLATFORM_REFUSAL


def test_classify_proto_policy_action_deny_is_platform_refusal() -> None:
    """
    Real native-harness policy-eval call sites (omnigent/inner/acp_executor.py,
    copilot_executor.py, goose_executor.py) don't compare against
    PolicyAction.DENY's own value "deny" — they compare a verdict's
    ``action`` against the proto-style token "POLICY_ACTION_DENY", which
    omnigent/server/routes/sessions/routes_hooks.py's
    _PHASE_TO_PROTO_ACTION maps PolicyAction.DENY onto. This must
    classify as PlatformRefusal exactly like the "deny" spelling.
    """
    result = classify_failure(None, None, {"policy_action": "POLICY_ACTION_DENY"})

    assert result is FailureNature.PLATFORM_REFUSAL


def test_proto_policy_action_deny_takes_precedence_over_retryable_flag() -> None:
    """
    A real proto-style DENY that also happens to carry
    context["retryable"]=True must still classify as PlatformRefusal, not
    Transient — refusal is checked first so a native-harness policy block
    is never laundered into a retry-worthy transient.
    """
    result = classify_failure(
        None, None, {"policy_action": "POLICY_ACTION_DENY", "retryable": True}
    )

    assert result is FailureNature.PLATFORM_REFUSAL


def test_classify_policy_denied_event_dump_is_platform_refusal() -> None:
    """
    A real omnigent.server.schemas.PolicyDeniedEvent (the
    "response.policy_denied" SSE event fired for a native-harness policy
    DENY) carries no error_code of its own — it must be recognized as a
    refusal from its dumped "type" field, not require a synthetic
    error_code the real event never has.
    """
    event = PolicyDeniedEvent(
        type="response.policy_denied",
        conversation_id="conv_abc123",
        reason="Blocked by policy.",
        phase="tool_call",
    )

    # Failure would mean the classifier can never recognize a real native
    # harness DENY signal, since PolicyDeniedEvent structurally has no
    # error_code to key off — it would fall through to Unknown instead.
    result = classify_failure(None, None, event.model_dump())

    assert result is FailureNature.PLATFORM_REFUSAL


@pytest.mark.parametrize("code", ["401", "403", "unauthorized", "forbidden"])
def test_classify_auth_refusal_codes_are_platform_refusal(code: str) -> None:
    """
    Both ErrorCode.UNAUTHORIZED / ErrorCode.FORBIDDEN's own string values
    ("unauthorized" / "forbidden", omnigent/errors.py) and the "401" /
    "403" HTTP-status strings PermanentLLMError.code actually carries for
    an LLM auth rejection (code=str(status) in
    omnigent/runtime/llm_retry.py's _classify_http_error) are
    platform-side refusals, not transient or agent-caused failures.
    """
    result = classify_failure(code, None, {})

    assert result is FailureNature.PLATFORM_REFUSAL


def test_refusal_takes_precedence_over_retryable_flag() -> None:
    """
    A BLOCKED tool status that also happens to carry
    context["retryable"]=True must still classify as PlatformRefusal —
    refusal is checked first so a policy block is never laundered into a
    retry-worthy transient.
    """
    result = classify_failure(None, None, {"tool_status": "blocked", "retryable": True})

    assert result is FailureNature.PLATFORM_REFUSAL


# ── classify_failure: AgentAttempt ───────────────────────────────────


def test_classify_tool_status_error_is_agent_attempt() -> None:
    """
    ToolCallStatus.ERROR — the tool ran (not blocked, not timed out) but
    the agent's own call to it failed, per the non-timeout exception
    branch in omnigent.runtime.tool_retry.execute_tool_with_retry — must
    classify as AgentAttempt.
    """
    exc = ValueError("Tool 'sql_query' raised ValueError: bad column name")

    result = classify_failure(None, exc, {"tool_status": "error", "tool_name": "sql_query"})

    # Failure would mean the agent's own mistake gets lumped in with
    # Unknown or Transient, exactly the dev-d1 conflation this taxonomy
    # exists to prevent.
    assert result is FailureNature.AGENT_ATTEMPT


# ── classify_failure: Unknown fallback ───────────────────────────────


def test_classify_no_signal_is_unknown() -> None:
    """
    No error_code, no exception, no recognized context key must fall back
    to Unknown rather than guessing AgentAttempt.
    """
    result = classify_failure(None, None, {})

    assert result is FailureNature.UNKNOWN


def test_classify_unrecognized_exception_is_unknown() -> None:
    """
    An exception type/error_code this module has no rule for must fall
    back to Unknown, not AgentAttempt — the module docstring's rationale
    for defaulting conservatively.
    """
    exc = RuntimeError("something unexpected happened")

    result = classify_failure("some_unrecognized_code", exc, {})

    assert result is FailureNature.UNKNOWN


def test_classify_permanent_llm_error_without_refusal_code_is_unknown() -> None:
    """
    A PermanentLLMError that isn't a context-window overflow and whose
    code isn't a recognized auth-refusal code carries no signal
    distinguishing "agent's fault" from "platform's fault" — must default
    to Unknown.
    """
    exc = PermanentLLMError("LLM returned HTTP 400: malformed request", code="400")

    result = classify_failure("400", exc, {})

    assert result is FailureNature.UNKNOWN


# ── FailureRegistry: record + summarize (triage) ─────────────────────


def test_record_and_records_round_trip(registry: FailureRegistry) -> None:
    """
    record() appends a FailureRecord and records() returns it back with
    the fields the caller supplied.
    """
    rec = registry.record(
        FailureNature.TRANSIENT,
        error_code="timeout",
        message="LLM request timed out",
        context={"session_id": "sess_1"},
        occurred_at=_at(0),
    )

    all_records = registry.records()

    assert all_records == [rec]
    assert rec.nature is FailureNature.TRANSIENT
    assert rec.context == {"session_id": "sess_1"}


def test_classify_and_record_combines_classification_and_logging(
    registry: FailureRegistry,
) -> None:
    """
    classify_and_record() classifies via classify_failure() and stores the
    result under that nature in one call.
    """
    rec = registry.classify_and_record(
        None,
        None,
        {"tool_status": "blocked"},
        message="Blocked by policy.",
        occurred_at=_at(0),
    )

    assert rec.nature is FailureNature.PLATFORM_REFUSAL
    assert registry.records() == [rec]


def test_summarize_counts_by_nature_within_window(registry: FailureRegistry) -> None:
    """
    summarize() counts records by nature, restricted to
    [since, until) — the triage query a future dashboard/alert would call
    to answer "how many refusals vs. transient errors in the last hour".
    """
    registry.record(FailureNature.TRANSIENT, occurred_at=_at(0))
    registry.record(FailureNature.TRANSIENT, occurred_at=_at(10))
    registry.record(FailureNature.PLATFORM_REFUSAL, occurred_at=_at(20))
    # Outside the queried window — must not be counted.
    registry.record(FailureNature.AGENT_ATTEMPT, occurred_at=_at(1000))

    summary = registry.summarize(since=_at(0), until=_at(100))

    # Failure would mean the triage summary either misses in-window
    # failures or leaks failures from outside the requested window.
    assert summary.counts_by_nature == {
        FailureNature.TRANSIENT: 2,
        FailureNature.PLATFORM_REFUSAL: 1,
    }
    assert summary.total == 3
    assert summary.window_start == _at(0)
    assert summary.window_end == _at(100)


def test_summarize_unbounded_window_counts_everything(registry: FailureRegistry) -> None:
    """
    summarize() with no since/until counts every recorded failure.
    """
    registry.record(FailureNature.UNKNOWN, occurred_at=_at(0))
    registry.record(FailureNature.AGENT_ATTEMPT, occurred_at=_at(10_000))

    summary = registry.summarize()

    assert summary.total == 2
    assert summary.counts_by_nature[FailureNature.UNKNOWN] == 1
    assert summary.counts_by_nature[FailureNature.AGENT_ATTEMPT] == 1


def test_summarize_omits_zero_count_natures(registry: FailureRegistry) -> None:
    """
    A nature with no matching records in the window is omitted from
    counts_by_nature entirely rather than reported as 0.
    """
    registry.record(FailureNature.TRANSIENT, occurred_at=_at(0))

    summary = registry.summarize()

    assert FailureNature.PLATFORM_REFUSAL not in summary.counts_by_nature


def test_clear_empties_the_registry(registry: FailureRegistry) -> None:
    """
    clear() discards all recorded failures.
    """
    registry.record(FailureNature.TRANSIENT, occurred_at=_at(0))

    registry.clear()

    assert registry.records() == []
