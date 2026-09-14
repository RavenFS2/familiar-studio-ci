"""Typed provider cooldown: turn a limit refusal into bounded wait state.

Both quota deaths in the 2026-08-31 benchmark run were discovered from
an error string *after* the fact: a harness reported
``You've hit your session limit - resets 1:10pm (UTC)`` and the
orchestrator had no typed state to act on — no reason, no ``retry_at``,
no way to park that provider lane and resume it exactly once. This
module is the missing decision layer.

Contract adapted from BerriAI/litellm's router cooldown machinery (MIT):
typed cooldown reasons, ``Retry-After`` parsing, an allowed-fails window
for generic (non-limit) failures, and a hard ceiling so no single
refusal can park a lane forever. Nothing here performs I/O, holds a
clock, or knows about harnesses: ``now`` is injected and every function
is pure, so the runner/store wiring (owned by ``FS-PROVIDER-COOLDOWN-01``)
stays a thin adapter — gather facts, call, obey.

Fail-closed direction is "do not hammer the provider": malformed state
or policy yields COOLING, never AVAILABLE. A naive (tz-less) ``now`` is
the caller's bug, not data, and raises.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# ── Outcomes ─────────────────────────────────────────────────────

AVAILABLE = "AVAILABLE"
COOLING = "COOLING"

# ── Limit kinds ──────────────────────────────────────────────────

SESSION_LIMIT = "SESSION_LIMIT"
RATE_LIMIT = "RATE_LIMIT"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
UNCLASSIFIED_LIMIT = "UNCLASSIFIED_LIMIT"

# ── Reason codes ─────────────────────────────────────────────────

EXPLICIT_RETRY_AT = "EXPLICIT_RETRY_AT"
LIMIT_WITHOUT_RETRY_AT = "LIMIT_WITHOUT_RETRY_AT"
FAILURE_THRESHOLD = "FAILURE_THRESHOLD"
COOLDOWN_CLAMPED = "COOLDOWN_CLAMPED"
MALFORMED_COOLDOWN_INPUT = "MALFORMED_COOLDOWN_INPUT"

# Cooldown applied when even the policy is untrustworthy — long enough
# that a broken configuration cannot become a hot retry loop.
_FALLBACK_COOLDOWN_S = 300

# Marker groups, most specific first: the vendor strings observed live
# plus the usual HTTP/billing shapes. Matched case-insensitively on the
# refusal text.
_KIND_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (SESSION_LIMIT, ("session limit",)),
    (RATE_LIMIT, ("rate limit", "rate_limit", "429", "too many requests")),
    (QUOTA_EXHAUSTED, ("quota", "credit balance", "monthly limit", "billing")),
    (UNCLASSIFIED_LIMIT, ("usage limit", "limit reached", "resets at", "resets ")),
)

# ``resets 1:10pm (UTC)`` / ``resets at 13:10 UTC`` / ``resets 9am``.
_RESET_RE = re.compile(
    r"resets(?:\s+at)?\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?",
    re.IGNORECASE,
)


def _require_aware(moment: datetime, name: str) -> datetime:
    """
    Return *moment* in UTC, rejecting a naive datetime.

    :param moment: The instant to check.
    :param name: Parameter name for the error message.
    :returns: The same instant normalized to UTC.
    :raises ValueError: When *moment* carries no timezone — a tz-aware
        clock is the caller's contract, and guessing a zone here would
        silently shift every cooldown.
    """
    if moment.tzinfo is None:
        raise ValueError(f"{name} must be tz-aware")
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class LimitSignal:
    """
    One classified provider limit refusal.

    :param kind: One of :data:`SESSION_LIMIT`, :data:`RATE_LIMIT`,
        :data:`QUOTA_EXHAUSTED`, :data:`UNCLASSIFIED_LIMIT`.
    :param retry_at: When the provider says work may resume, or
        ``None`` when it said nothing usable.
    :param detail: The marker that classified the text, for evidence.
    """

    kind: str
    retry_at: datetime | None
    detail: str


@dataclass(frozen=True, slots=True)
class CooldownPolicy:
    """
    Bounds for one provider lane. All values must be positive ints.

    :param default_cooldown_s: Wait applied to a limit that named no
        resume time, and to a tripped failure threshold.
    :param allowed_fails: Generic (non-limit) failures tolerated inside
        ``fail_window_s`` before the lane cools.
    :param fail_window_s: Sliding window for the failure streak; a gap
        longer than this starts the streak over.
    :param max_cooldown_s: Ceiling on any single cooldown — a bogus or
        hostile resume time cannot park the lane beyond this. Defaults
        to the 5-hour Claude billing block (see
        :mod:`omnigent.research.usage_blocks`), the longest wait a
        legitimate session reset produces: a tighter ceiling (an hour)
        would truncate a real ``resets 1:10pm`` two hours out and send
        the lane back into the same refusal.
    """

    default_cooldown_s: int = 300
    allowed_fails: int = 3
    fail_window_s: int = 600
    max_cooldown_s: int = 5 * 60 * 60


@dataclass(frozen=True, slots=True)
class CooldownState:
    """
    Cooldown state for one provider lane; immutable, advanced by the
    ``record_*`` functions.

    :param consecutive_failures: Failure streak inside the window.
    :param cooling_until: Instant the lane may be used again, or
        ``None`` when it is not cooling.
    :param last_failure_at: Instant of the most recent failure.
    :param cooldown_reasons: Why the current cooldown started.
    """

    consecutive_failures: int
    cooling_until: datetime | None
    last_failure_at: datetime | None
    cooldown_reasons: tuple[str, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class CooldownDecision:
    """
    Whether a provider lane may be used at one instant.

    :param outcome: :data:`AVAILABLE` or :data:`COOLING`.
    :param resume_at: When the lane becomes available (``None`` when it
        already is).
    :param remaining_seconds: Whole seconds left of the cooldown.
    :param reason_codes: Why the lane is cooling; empty when available.
    """

    outcome: str
    resume_at: datetime | None
    remaining_seconds: int
    reason_codes: tuple[str, ...]


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_valid_policy(policy: CooldownPolicy) -> bool:
    return all(
        _is_positive_int(value)
        for value in (
            policy.default_cooldown_s,
            policy.allowed_fails,
            policy.fail_window_s,
            policy.max_cooldown_s,
        )
    )


def _is_valid_state(state: CooldownState) -> bool:
    failures = state.consecutive_failures
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
        return False
    for moment in (state.cooling_until, state.last_failure_at):
        if moment is None:
            continue
        if not isinstance(moment, datetime) or moment.tzinfo is None:
            return False
    return isinstance(state.cooldown_reasons, tuple)


def _parse_retry_after(value: str, now: datetime) -> datetime | None:
    """
    Parse a ``Retry-After`` value (delay seconds or HTTP-date).

    :param value: The raw header value, e.g. ``"120"`` or
        ``"Mon, 31 Aug 2026 12:00:00 GMT"``.
    :param now: Reference instant for a relative delay.
    :returns: The resume instant, or ``None`` when unparsable.
    """
    text = value.strip()
    if not text:
        return None
    try:
        return now + timedelta(seconds=int(text))
    except (ValueError, OverflowError):
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        # Provider headers are untrusted. Unrepresentable delays/dates
        # still mean a limit refusal; the caller applies its bounded default.
        return None


def _parse_reset_clause(text: str, now: datetime) -> datetime | None:
    """
    Resolve a ``resets <time>`` clause to the next such instant.

    The observed vendor strings quote UTC (``resets 1:10pm (UTC)``), so
    a clause without an explicit zone is read as UTC. The result is the
    next occurrence strictly after *now*, so a time already past today
    rolls to tomorrow.

    :param text: The refusal text.
    :param now: Reference instant (UTC).
    :returns: The resume instant, or ``None`` when no clause matched.
    """
    match = _RESET_RE.search(text)
    if match is None:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    meridiem = (match.group("meridiem") or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def parse_limit_signal(
    text: str,
    *,
    now: datetime,
    retry_after: str | None = None,
) -> LimitSignal | None:
    """
    Classify a provider refusal, extracting a resume time when stated.

    :param text: The refusal text as the harness surfaced it.
    :param now: Current instant (tz-aware); injected, never read from
        the clock here.
    :param retry_after: Optional ``Retry-After`` header value, which
        takes precedence over a ``resets ...`` clause in the prose.
    :returns: The :class:`LimitSignal`, or ``None`` when the text is
        not a limit refusal at all (an ordinary error stays ordinary).
    :raises ValueError: When *now* is naive.
    """
    reference = _require_aware(now, "now")
    haystack = (text or "").lower()
    if not haystack.strip():
        return None
    for kind, markers in _KIND_MARKERS:
        matched = next((marker for marker in markers if marker in haystack), None)
        if matched is None:
            continue
        retry_at = _parse_retry_after(retry_after, reference) if retry_after else None
        if retry_at is None:
            retry_at = _parse_reset_clause(haystack, reference)
        return LimitSignal(kind=kind, retry_at=retry_at, detail=matched)
    return None


def new_cooldown_state() -> CooldownState:
    """:returns: A fresh state: no failures, not cooling."""
    return CooldownState(
        consecutive_failures=0,
        cooling_until=None,
        last_failure_at=None,
        cooldown_reasons=(),
    )


def record_success(state: CooldownState) -> CooldownState:
    """
    Clear the failure streak and any cooldown after a successful call.

    :param state: The current state (ignored except for its shape).
    :returns: A fresh state.
    """
    del state
    return new_cooldown_state()


def record_failure(
    state: CooldownState,
    signal: LimitSignal | None,
    policy: CooldownPolicy,
    *,
    now: datetime,
) -> CooldownState:
    """
    Advance the lane's state after one failed call.

    A :class:`LimitSignal` cools the lane immediately: until its
    ``retry_at`` when the provider named a usable one (clamped to
    ``max_cooldown_s``), otherwise for ``default_cooldown_s``. A generic
    failure (``signal=None``) only cools once the streak reaches
    ``allowed_fails`` inside ``fail_window_s`` — one transient error is
    not a reason to park a provider.

    :param state: Current state.
    :param signal: The classified limit refusal, or ``None`` for a
        generic failure (crash, timeout, transport error).
    :param policy: Active bounds.
    :param now: Current instant (tz-aware).
    :returns: The new state.
    :raises ValueError: When *now* is naive.
    """
    reference = _require_aware(now, "now")
    if not _is_valid_policy(policy) or not _is_valid_state(state):
        seconds = (
            policy.default_cooldown_s
            if _is_positive_int(policy.default_cooldown_s)
            else _FALLBACK_COOLDOWN_S
        )
        return CooldownState(
            consecutive_failures=1,
            cooling_until=reference + timedelta(seconds=seconds),
            last_failure_at=reference,
            cooldown_reasons=(MALFORMED_COOLDOWN_INPUT,),
        )

    within_window = (
        state.last_failure_at is not None
        and (reference - state.last_failure_at).total_seconds() <= policy.fail_window_s
    )
    failures = state.consecutive_failures + 1 if within_window else 1
    default_until = reference + timedelta(
        seconds=min(policy.default_cooldown_s, policy.max_cooldown_s)
    )

    cooling_until = state.cooling_until
    reasons = state.cooldown_reasons
    if signal is not None:
        ceiling = reference + timedelta(seconds=policy.max_cooldown_s)
        retry_at = signal.retry_at
        if retry_at is not None and retry_at.tzinfo is not None and retry_at > reference:
            if retry_at > ceiling:
                cooling_until, reasons = ceiling, (EXPLICIT_RETRY_AT, COOLDOWN_CLAMPED)
            else:
                cooling_until, reasons = retry_at, (EXPLICIT_RETRY_AT,)
        else:
            # A limit with no usable resume time still means "stop now".
            cooling_until, reasons = default_until, (LIMIT_WITHOUT_RETRY_AT,)
    elif failures >= policy.allowed_fails:
        cooling_until, reasons = default_until, (FAILURE_THRESHOLD,)

    return CooldownState(
        consecutive_failures=failures,
        cooling_until=cooling_until,
        last_failure_at=reference,
        cooldown_reasons=reasons,
    )


def evaluate_cooldown(
    state: CooldownState,
    policy: CooldownPolicy,
    *,
    now: datetime,
) -> CooldownDecision:
    """
    Decide whether the lane may be used at *now*.

    Total and pure. Malformed state or policy fails closed to
    :data:`COOLING` carrying :data:`MALFORMED_COOLDOWN_INPUT` — an
    untrustworthy cooldown record must never read as "go ahead".

    :param state: Current state.
    :param policy: Active bounds.
    :param now: Current instant (tz-aware).
    :returns: The :class:`CooldownDecision`.
    :raises ValueError: When *now* is naive.
    """
    reference = _require_aware(now, "now")
    if not _is_valid_policy(policy) or not _is_valid_state(state):
        seconds = (
            policy.default_cooldown_s
            if _is_positive_int(policy.default_cooldown_s)
            else _FALLBACK_COOLDOWN_S
        )
        return CooldownDecision(
            outcome=COOLING,
            resume_at=reference + timedelta(seconds=seconds),
            remaining_seconds=seconds,
            reason_codes=(MALFORMED_COOLDOWN_INPUT,),
        )
    until = state.cooling_until
    if until is not None and until > reference:
        return CooldownDecision(
            outcome=COOLING,
            resume_at=until,
            remaining_seconds=int((until - reference).total_seconds()),
            reason_codes=state.cooldown_reasons,
        )
    return CooldownDecision(
        outcome=AVAILABLE,
        resume_at=None,
        remaining_seconds=0,
        reason_codes=(),
    )
