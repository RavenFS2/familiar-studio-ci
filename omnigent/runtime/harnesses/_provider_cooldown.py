"""In-memory limit backoff for one harness instance's conversations.

This boundary has no reliable provider/account identity. State is deliberately
conversation-scoped, resets with the harness process, and never retries work.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from omnigent.orchestration.provider_cooldown import (
    COOLING,
    CooldownDecision,
    CooldownPolicy,
    CooldownState,
    LimitSignal,
    evaluate_cooldown,
    new_cooldown_state,
    parse_limit_signal,
    record_failure,
)
from omnigent.server.schemas import ErrorDetail

_logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Read the clock at the I/O boundary; the kernel stays deterministic."""
    return datetime.now(timezone.utc)


class ProviderCooldownError(RuntimeError):
    """A typed, non-retryable refusal containing no provider response body."""

    def __init__(self, decision: CooldownDecision) -> None:
        self.reason_codes = decision.reason_codes
        self.retry_at = decision.resume_at.isoformat() if decision.resume_at else None
        super().__init__(
            f"Provider cooldown: {', '.join(self.reason_codes)}. "
            f"Retry at {self.retry_at}; no invocation was replayed."
        )

    def error_detail(self) -> ErrorDetail:
        return ErrorDetail(
            code="provider_cooldown",
            message=str(self),
            resets_at=self.retry_at,
            cause=", ".join(self.reason_codes),
        )


class HarnessCooldown:
    """Gate subsequent calls only after explicit limit-shaped refusals."""

    def __init__(
        self,
        *,
        store: Any = None,
        provider_family: str | None = None,
        account_key: str | None = None,
    ) -> None:
        self._states: dict[str, CooldownState] = {}
        self._policy = CooldownPolicy()
        # Durable lane state, when this process can reach the database and
        # knows the lane it draws on. Purely additive: the in-memory gate
        # still decides this process's own calls either way.
        self._store = store
        self._provider_family = provider_family
        self._account_key = account_key

    def _persist(self, signal: LimitSignal, now: datetime) -> None:
        """Publish this refusal to every other chooser, or keep it local.

        A failure to record must never turn a typed provider refusal into a
        different error: the caller still gets its non-retryable cooldown.
        """
        if self._store is None or not self._provider_family or not self._account_key:
            return
        try:
            self._store.record_signal(self._provider_family, self._account_key, signal, now=now)
        except Exception:
            _logger.warning("Provider quota state could not be recorded", exc_info=True)

    def check(self, conversation: str) -> None:
        state = self._states.get(conversation)
        if state is None:
            return
        decision = evaluate_cooldown(state, self._policy, now=utc_now())
        if decision.outcome == COOLING:
            raise ProviderCooldownError(decision)
        self.success(conversation)

    def success(self, conversation: str) -> None:
        self._states.pop(conversation, None)

    def failure(self, conversation: str, exception: Exception) -> ProviderCooldownError | None:
        # Preserve recovery-specific errors and never turn unrelated generic
        # failures into provider throttling. Inspect only failed invocations,
        # not model output, tool results, or user prompts.
        if getattr(exception, "code", None) == "runner_turn_context_desync":
            return None
        now = utc_now()
        response = getattr(exception, "response", None)
        headers = getattr(response, "headers", None)
        retry_after = headers.get("retry-after") if isinstance(headers, Mapping) else None
        if not isinstance(retry_after, str):
            retry_after = None
        code = getattr(exception, "code", "")
        code_marker = {
            "rate_limit_exceeded": "rate limit",
            "provider_limit": "usage limit",
            "insufficient_quota": "quota",
            "quota_exhausted": "quota",
        }.get(code if isinstance(code, str) else "", "")
        if getattr(response, "status_code", None) == 429:
            code_marker = "rate limit"
        signal = parse_limit_signal(f"{code_marker} {exception}", now=now, retry_after=retry_after)
        if signal is None:
            return None
        state = record_failure(new_cooldown_state(), signal, self._policy, now=now)
        self._states[conversation] = state
        self._persist(signal, now)
        return ProviderCooldownError(evaluate_cooldown(state, self._policy, now=now))
