"""Typed failure classification registry.

Distinguishes three different reasons a dispatched agent turn can come
back failed — the agent's own attempt going wrong, the platform
refusing the action, or a transient infra hiccup — so triage and
future retry logic can treat them differently instead of lumping them
together.

Motivation (dev-d1): a production incident where the dispatch/retry
path could not tell an agent's own failure apart from a platform-side
policy refusal or a transient network blip, and burned through its
retry budget retrying refusals and agent-caused failures as if they
were transient. This module does not change that control flow — see
:mod:`omnigent.runtime.llm_retry` and :mod:`omnigent.runtime.tool_retry`
for the actual retry loops, which are out of scope here — it only adds
the classification + read-only triage primitives a follow-up task can
wire in.

Grounded in real repo signals rather than invented ones:

- **Transient**: :class:`omnigent.llms.errors.RetryableLLMError` and the
  exception types :func:`omnigent.runtime.llm_retry.classify_llm_error`
  already treats as transient (``httpx.TimeoutException``,
  ``httpx.NetworkError``, bare ``ConnectionError``, stdlib
  ``TimeoutError`` as raised by
  :func:`omnigent.runtime.tool_retry.call_tool_with_timeout`), plus the
  HTTP/error codes those call sites stamp (``"timeout"``,
  ``"connection_error"``, and retryable HTTP statuses such as ``429``,
  ``500``, ``502``, ``503``).
- **PlatformRefusal**: an explicit platform-side deny — mirrors
  ``omnigent.spec.types.PolicyAction.DENY`` (value ``"deny"``) *and*
  the proto-style ``"POLICY_ACTION_DENY"`` token that native-harness
  policy-eval call sites actually compare against (e.g.
  ``omnigent/inner/acp_executor.py``, ``copilot_executor.py``,
  ``goose_executor.py``, mapped from ``PolicyAction.DENY`` in
  ``omnigent/server/routes/sessions/routes_hooks.py``'s
  ``_PHASE_TO_PROTO_ACTION``), ``omnigent.inner.executor.ToolCallStatus.BLOCKED``
  (see ``omnigent/inner/executor.py`` and the goose/qwen executors'
  "blocked by policy" call sites), the ``response.policy_denied`` SSE
  event (``omnigent.server.schemas.PolicyDeniedEvent`` — which carries
  no error code of its own, so it's recognized by its ``"type"`` field
  rather than via ``error_code``), and auth-refusal codes — both
  ``ErrorCode.UNAUTHORIZED``/``ErrorCode.FORBIDDEN``'s own string
  values (``"unauthorized"``, ``"forbidden"``, ``omnigent/errors.py``)
  and the ``"401"``/``"403"`` HTTP-status strings that
  ``PermanentLLMError.code`` actually carries (``code=str(status)``,
  ``omnigent/runtime/llm_retry.py``'s ``_classify_http_error``) — the
  two never coincide in one live signal, so both are accepted.
- **AgentAttempt**: the agent's own attempt failed on its own terms —
  mirrors ``ToolCallStatus.ERROR``, i.e. the tool ran (it was neither
  blocked nor did it time out) but raised or returned an error, per
  ``omnigent.runtime.tool_retry.execute_tool_with_retry``'s non-timeout
  exception branch.
- **Unknown**: no recognized signal at all. Deliberately the default —
  guessing AgentAttempt for an unrecognized failure would repeat the
  dev-d1 mistake in the opposite direction (treating everything as the
  agent's fault).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, TypeAlias

import httpx

from omnigent.llms.errors import ContextWindowExceededError, PermanentLLMError, RetryableLLMError

# Context dict passed to classify_failure(). Heterogeneous JSON-shaped
# call-site data (tool name, session id, the raw ToolCallStatus /
# PolicyAction string value, etc.) — see the module docstring for the
# recognized keys ("tool_status", "policy_action", "retryable").
FailureContext: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


class FailureNature(str, enum.Enum):
    """Closed taxonomy of why a dispatched attempt came back failed.

    :cvar AGENT_ATTEMPT: The agent's own attempt failed on its own
        terms (e.g. a tool it invoked ran and errored) — not a platform
        refusal, not infra.
    :cvar PLATFORM_REFUSAL: The platform itself declined to proceed
        (policy DENY, a blocked tool call, an auth refusal).
    :cvar TRANSIENT: An infra-level hiccup that a later retry might not
        hit again (timeout, connection reset, rate limit / 5xx).
    :cvar UNKNOWN: No recognized signal. The safe default — see the
        module docstring for why this is not folded into AGENT_ATTEMPT.
    """

    AGENT_ATTEMPT = "agent_attempt"
    PLATFORM_REFUSAL = "platform_refusal"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


# Error codes stamped by omnigent.runtime.llm_retry.classify_llm_error /
# _classify_http_error on RetryableLLMError, plus the raw HTTP status
# strings it treats as retryable by default (see RetryPolicy.retryable_status_codes,
# omnigent/spec/types.py — (429, 500, 502, 503, 504) is the default tuple).
_TRANSIENT_ERROR_CODES: frozenset[str] = frozenset(
    {"timeout", "connection_error", "429", "500", "502", "503", "504"}
)

# Error codes that signal an explicit platform-side refusal rather than
# a normal failure. Two distinct sources, both accepted since they never
# coincide on one live signal:
#   - ErrorCode.UNAUTHORIZED / ErrorCode.FORBIDDEN's own string values
#     (omnigent/errors.py: "unauthorized" / "forbidden").
#   - The "401" / "403" HTTP-status strings that PermanentLLMError.code
#     actually carries when an LLM call gets an auth-rejection response
#     (code=str(status) in _classify_http_error, omnigent/runtime/llm_retry.py) —
#     distinct from ErrorCode, which is never raised on that path.
_REFUSAL_ERROR_CODES: frozenset[str] = frozenset(
    {"401", "403", "unauthorized", "forbidden", "policy_denied", "blocked_by_policy"}
)

# omnigent.spec.types.PolicyAction.DENY.value plus the proto-style token
# real executor call sites compare against, and ToolCallStatus values —
# duplicated as plain strings (not imported) so this read-only module has
# no import-time dependency on the policy engine or executor modules it
# must not couple to. Keep in sync with:
#   - omnigent/spec/types.py: PolicyAction (value "deny")
#   - omnigent/server/routes/sessions/routes_hooks.py: _PHASE_TO_PROTO_ACTION
#     maps PolicyAction.DENY -> "POLICY_ACTION_DENY", the literal string
#     native-harness call sites (acp_executor.py, copilot_executor.py,
#     goose_executor.py) compare a policy verdict's ``action`` against.
#   - omnigent/inner/executor.py: ToolCallStatus
_POLICY_ACTION_DENY_VALUES = frozenset({"deny", "POLICY_ACTION_DENY"})
_TOOL_STATUS_BLOCKED = "blocked"
_TOOL_STATUS_ERROR = "error"

# omnigent.server.schemas.PolicyDeniedEvent.type — the "response.policy_denied"
# SSE event fired for a native-harness policy DENY. The event carries no
# error code of its own (see the class docstring: "Fire-and-forget and
# observational"), so a caller handing this event's dumped fields to
# classify_failure as `context` needs a signal keyed off the event shape
# itself rather than error_code.
_POLICY_DENIED_EVENT_TYPE = "response.policy_denied"


def classify_failure(
    error_code: str | None,
    exception: BaseException | None,
    context: FailureContext,
) -> FailureNature:
    """Classify a dispatched attempt's failure into a :class:`FailureNature`.

    Checked in order — refusal first (it is the most specific, actionable
    signal and must never be mistaken for a retry-worthy transient),
    then transient, then agent-attempt, then the unknown fallback:

    1. **PlatformRefusal** when ``context["policy_action"]`` is
       ``"deny"`` or the proto-style ``"POLICY_ACTION_DENY"``,
       ``context["tool_status"] == "blocked"``,
       ``context["type"] == "response.policy_denied"`` (a dumped
       :class:`~omnigent.server.schemas.PolicyDeniedEvent`), or
       ``error_code`` is a known refusal code (``"401"``, ``"403"``,
       ``"unauthorized"``, ``"forbidden"``, ``"policy_denied"``,
       ``"blocked_by_policy"``).
    2. **Transient** when *exception* is a
       :class:`~omnigent.llms.errors.RetryableLLMError` (and not the
       ``ContextWindowExceededError`` subclass, which is
       compact-and-retry, not infra-transient), one of the exception
       types :func:`omnigent.runtime.llm_retry.classify_llm_error`
       treats as transient (``httpx.TimeoutException``,
       ``httpx.NetworkError``, bare ``ConnectionError``), the stdlib
       ``TimeoutError`` raised by tool-call timeout enforcement, when
       ``context["retryable"]`` is ``True`` (mirrors
       ``ExecutorError.retryable``), or ``error_code`` is a known
       transient code.
    3. **AgentAttempt** when ``context["tool_status"] == "error"`` —
       the tool ran to completion but the agent's own call to it
       failed.
    4. **Unknown** otherwise.

    :param error_code: Provider/executor-stamped error code if any,
        e.g. ``"429"``, ``"timeout"``, ``"policy_denied"``. ``None``
        when the call site has no code to report.
    :param exception: The raised exception, if the failure originated
        from one. ``None`` for failures reported only via
        ``error_code``/``context`` (e.g. a tool result carrying
        ``status="blocked"`` with no exception).
    :param context: Free-form call-site context. Recognized keys:
        ``"tool_status"`` (a :class:`omnigent.inner.executor.ToolCallStatus`
        value string), ``"policy_action"`` (a
        :class:`omnigent.spec.types.PolicyAction` value string, or the
        proto-style ``"POLICY_ACTION_DENY"`` token real executor call
        sites use), ``"type"`` (an SSE event's ``type`` field — e.g.
        ``"response.policy_denied"`` from a dumped
        :class:`~omnigent.server.schemas.PolicyDeniedEvent`), and
        ``"retryable"`` (bool, mirrors
        :attr:`omnigent.inner.executor.ExecutorError.retryable`).
        Unrecognized keys are ignored by classification but are kept
        verbatim by :meth:`FailureRegistry.record` for triage.
    :returns: The classified :class:`FailureNature`.
    """
    if context.get("policy_action") in _POLICY_ACTION_DENY_VALUES:
        return FailureNature.PLATFORM_REFUSAL
    if context.get("tool_status") == _TOOL_STATUS_BLOCKED:
        return FailureNature.PLATFORM_REFUSAL
    if context.get("type") == _POLICY_DENIED_EVENT_TYPE:
        return FailureNature.PLATFORM_REFUSAL
    if error_code in _REFUSAL_ERROR_CODES:
        return FailureNature.PLATFORM_REFUSAL

    if isinstance(exception, ContextWindowExceededError):
        # Subclasses PermanentLLMError but is recoverable-after-compaction,
        # not infra-transient and not the agent's fault — closest concrete
        # nature is Unknown rather than inventing a fifth bucket for it.
        return FailureNature.UNKNOWN
    if isinstance(exception, RetryableLLMError):
        return FailureNature.TRANSIENT
    if isinstance(
        exception, (httpx.TimeoutException, httpx.NetworkError, ConnectionError, TimeoutError)
    ):
        return FailureNature.TRANSIENT
    if context.get("retryable") is True:
        return FailureNature.TRANSIENT
    if error_code in _TRANSIENT_ERROR_CODES:
        return FailureNature.TRANSIENT

    if context.get("tool_status") == _TOOL_STATUS_ERROR:
        return FailureNature.AGENT_ATTEMPT
    if isinstance(exception, PermanentLLMError):
        # A genuine non-context-window PermanentLLMError (auth is
        # already caught above via error_code) carries no signal that
        # distinguishes "agent's fault" from "platform's fault" —
        # default to Unknown rather than guess.
        return FailureNature.UNKNOWN

    return FailureNature.UNKNOWN


@dataclass(frozen=True)
class FailureRecord:
    """One classified failure, as logged for later triage.

    :param nature: The classified :class:`FailureNature`.
    :param occurred_at: UTC timestamp the failure was recorded.
    :param error_code: The error code passed to :func:`classify_failure`,
        if any.
    :param message: Human-readable description of the failure, e.g.
        ``describe_exception(exc)`` (see
        :func:`omnigent.inner.executor.describe_exception`). Empty
        string when the caller has no message to attach.
    :param context: A shallow copy of the context dict passed to
        :func:`classify_failure`, kept verbatim for triage even though
        classification only reads a few known keys.
    """

    nature: FailureNature
    occurred_at: datetime
    error_code: str | None = None
    message: str = ""
    context: FailureContext = field(default_factory=dict)


@dataclass
class FailureSummary:
    """Triage summary of classified failures over a time window.

    :param window_start: Inclusive lower bound of the window, or
        ``None`` if unbounded.
    :param window_end: Exclusive upper bound of the window, or
        ``None`` if unbounded.
    :param counts_by_nature: Number of records matching the window,
        keyed by :class:`FailureNature`. Natures with zero matching
        records are omitted rather than reported as ``0``.
    :param total: Sum of ``counts_by_nature.values()``, provided so
        callers don't need to re-sum it.
    """

    window_start: datetime | None
    window_end: datetime | None
    counts_by_nature: dict[FailureNature, int]
    total: int


class FailureRegistry:
    """In-memory log of classified failures, queryable for triage.

    Deliberately simple (a list behind a lock-free append — Omnigent's
    dispatch loop is single-threaded per session) so a future task can
    wire :func:`classify_failure` into the retry/dispatch path and call
    :meth:`record` there without pulling in a persistence dependency.
    Process-lifetime only: records do not survive a restart. A future
    task can swap the backing store without changing the
    record/summarize call sites if durability is later needed.
    """

    def __init__(self) -> None:
        self._records: list[FailureRecord] = []

    def record(
        self,
        nature: FailureNature,
        *,
        error_code: str | None = None,
        message: str = "",
        context: FailureContext | None = None,
        occurred_at: datetime | None = None,
    ) -> FailureRecord:
        """Append a classified failure to the log.

        :param nature: The classified :class:`FailureNature`.
        :param error_code: The error code that was classified, if any.
        :param message: Human-readable description of the failure.
        :param context: Call-site context to keep for triage. ``None``
            is stored as an empty dict.
        :param occurred_at: Timestamp to record. Defaults to
            ``datetime.now(timezone.utc)``; callers pass an explicit
            value in tests for deterministic window queries.
        :returns: The :class:`FailureRecord` that was appended.
        """
        record = FailureRecord(
            nature=nature,
            occurred_at=occurred_at if occurred_at is not None else datetime.now(timezone.utc),
            error_code=error_code,
            message=message,
            context=dict(context) if context is not None else {},
        )
        self._records.append(record)
        return record

    def classify_and_record(
        self,
        error_code: str | None,
        exception: BaseException | None,
        context: FailureContext,
        *,
        message: str = "",
        occurred_at: datetime | None = None,
    ) -> FailureRecord:
        """Classify a failure via :func:`classify_failure` and log it in one call.

        :param error_code: Forwarded to :func:`classify_failure`.
        :param exception: Forwarded to :func:`classify_failure`.
        :param context: Forwarded to :func:`classify_failure` and kept
            verbatim on the resulting record.
        :param message: Human-readable description of the failure.
        :param occurred_at: Timestamp to record; see :meth:`record`.
        :returns: The :class:`FailureRecord` that was appended.
        """
        nature = classify_failure(error_code, exception, context)
        return self.record(
            nature,
            error_code=error_code,
            message=message,
            context=context,
            occurred_at=occurred_at,
        )

    def records(self) -> list[FailureRecord]:
        """Return all recorded failures, oldest first.

        :returns: A new list (safe to mutate) of every
            :class:`FailureRecord` logged so far.
        """
        return list(self._records)

    def summarize(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> FailureSummary:
        """Count recorded failures by nature within ``[since, until)``.

        :param since: Inclusive lower bound on ``occurred_at``. ``None``
            means unbounded (no lower limit).
        :param until: Exclusive upper bound on ``occurred_at``. ``None``
            means unbounded (no upper limit).
        :returns: A :class:`FailureSummary` with per-nature counts for
            the matching records.
        """
        counts: dict[FailureNature, int] = {}
        for rec in self._records:
            if since is not None and rec.occurred_at < since:
                continue
            if until is not None and rec.occurred_at >= until:
                continue
            counts[rec.nature] = counts.get(rec.nature, 0) + 1
        return FailureSummary(
            window_start=since,
            window_end=until,
            counts_by_nature=counts,
            total=sum(counts.values()),
        )

    def clear(self) -> None:
        """Discard all recorded failures.

        Exposed mainly for test isolation; production callers generally
        don't need to clear a process-lifetime triage log.
        """
        self._records.clear()
