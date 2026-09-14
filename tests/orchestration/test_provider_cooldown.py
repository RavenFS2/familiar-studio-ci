"""Tests for the provider cooldown kernel (litellm router contract).

Grounded in a real incident: two benchmark sessions died on
``You've hit your session limit - resets 1:10pm (UTC)`` and the platform
only learned about it from an error string afterwards. These pins fix
the contract for turning such a refusal into typed, bounded cooldown
state that a scheduler can obey.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from omnigent.orchestration.provider_cooldown import (
    AVAILABLE,
    COOLDOWN_CLAMPED,
    COOLING,
    EXPLICIT_RETRY_AT,
    FAILURE_THRESHOLD,
    LIMIT_WITHOUT_RETRY_AT,
    MALFORMED_COOLDOWN_INPUT,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    SESSION_LIMIT,
    UNCLASSIFIED_LIMIT,
    CooldownPolicy,
    CooldownState,
    evaluate_cooldown,
    new_cooldown_state,
    parse_limit_signal,
    record_failure,
    record_success,
)

_NOW = datetime(2026, 8, 31, 11, 9, 44, tzinfo=timezone.utc)


# ── parse_limit_signal ───────────────────────────────────────────────────────


def test_ordinary_error_text_is_not_a_limit() -> None:
    assert parse_limit_signal("TypeError: object is not subscriptable", now=_NOW) is None
    assert parse_limit_signal("", now=_NOW) is None


def test_live_claude_session_limit_text_resolves_reset_time() -> None:
    # The exact string observed live in runner logs.
    signal = parse_limit_signal("You've hit your session limit - resets 1:10pm (UTC)", now=_NOW)
    assert signal is not None
    assert signal.kind == SESSION_LIMIT
    assert signal.retry_at == datetime(2026, 8, 31, 13, 10, tzinfo=timezone.utc)


def test_reset_time_already_past_rolls_to_next_day() -> None:
    signal = parse_limit_signal(
        "You've hit your session limit - resets 1:10pm (UTC)",
        now=datetime(2026, 8, 31, 14, 0, tzinfo=timezone.utc),
    )
    assert signal is not None
    assert signal.retry_at == datetime(2026, 9, 1, 13, 10, tzinfo=timezone.utc)


def test_reset_time_without_minutes() -> None:
    signal = parse_limit_signal("session limit reached, resets 9am (UTC)", now=_NOW)
    assert signal is not None
    assert signal.retry_at == datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc) + timedelta(days=1)


def test_rate_limit_uses_retry_after_seconds() -> None:
    signal = parse_limit_signal("429 Too Many Requests", now=_NOW, retry_after="120")
    assert signal is not None
    assert signal.kind == RATE_LIMIT
    assert signal.retry_at == _NOW + timedelta(seconds=120)


def test_rate_limit_accepts_http_date_retry_after() -> None:
    signal = parse_limit_signal(
        "rate limit exceeded", now=_NOW, retry_after="Mon, 31 Aug 2026 12:00:00 GMT"
    )
    assert signal is not None
    assert signal.retry_at == datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)


def test_unparsable_retry_after_degrades_to_no_retry_at() -> None:
    signal = parse_limit_signal("rate limit exceeded", now=_NOW, retry_after="soon")
    assert signal is not None
    assert signal.kind == RATE_LIMIT
    assert signal.retry_at is None


def test_quota_text_classifies_without_retry_at() -> None:
    signal = parse_limit_signal("Your credit balance is too low to run this request", now=_NOW)
    assert signal is not None
    assert signal.kind == QUOTA_EXHAUSTED
    assert signal.retry_at is None


def test_limit_shaped_but_unclassifiable_text_is_unclassified() -> None:
    signal = parse_limit_signal("usage limit reached for this model", now=_NOW)
    assert signal is not None
    assert signal.kind == UNCLASSIFIED_LIMIT


def test_parse_rejects_naive_now() -> None:
    with pytest.raises(ValueError, match="tz-aware"):
        parse_limit_signal("rate limit", now=datetime(2026, 8, 31, 11, 0))  # noqa: DTZ001


# ── record_failure / cooldown state ──────────────────────────────────────────


def test_limit_with_retry_at_cools_until_that_instant() -> None:
    signal = parse_limit_signal("You've hit your session limit - resets 1:10pm (UTC)", now=_NOW)
    assert signal is not None
    state = record_failure(new_cooldown_state(), signal, CooldownPolicy(), now=_NOW)
    assert state.cooling_until == signal.retry_at
    decision = evaluate_cooldown(state, CooldownPolicy(), now=_NOW)
    assert decision.outcome == COOLING
    assert decision.resume_at == signal.retry_at
    assert EXPLICIT_RETRY_AT in decision.reason_codes


def test_far_future_retry_at_is_clamped_to_the_ceiling() -> None:
    # A bogus/hostile reset date must not park a provider lane forever.
    signal = parse_limit_signal("rate limit", now=_NOW, retry_after="999999")
    assert signal is not None
    policy = CooldownPolicy(max_cooldown_s=3600)
    state = record_failure(new_cooldown_state(), signal, policy, now=_NOW)
    assert state.cooling_until == _NOW + timedelta(seconds=3600)
    decision = evaluate_cooldown(state, policy, now=_NOW)
    assert COOLDOWN_CLAMPED in decision.reason_codes


def test_past_retry_at_does_not_create_negative_cooldown() -> None:
    signal = parse_limit_signal("rate limit", now=_NOW, retry_after="-30")
    assert signal is not None
    state = record_failure(new_cooldown_state(), signal, CooldownPolicy(), now=_NOW)
    # Falls back to the default cooldown rather than a past instant.
    assert state.cooling_until == _NOW + timedelta(seconds=CooldownPolicy().default_cooldown_s)


def test_limit_without_retry_at_cools_immediately() -> None:
    signal = parse_limit_signal("Your credit balance is too low", now=_NOW)
    assert signal is not None
    policy = CooldownPolicy(default_cooldown_s=300)
    state = record_failure(new_cooldown_state(), signal, policy, now=_NOW)
    decision = evaluate_cooldown(state, policy, now=_NOW)
    assert decision.outcome == COOLING
    assert decision.resume_at == _NOW + timedelta(seconds=300)
    assert LIMIT_WITHOUT_RETRY_AT in decision.reason_codes


def test_generic_failures_cool_only_at_the_threshold() -> None:
    policy = CooldownPolicy(allowed_fails=3, default_cooldown_s=300)
    state = new_cooldown_state()
    for index in range(2):
        state = record_failure(state, None, policy, now=_NOW + timedelta(seconds=index))
        assert evaluate_cooldown(state, policy, now=_NOW).outcome == AVAILABLE
    state = record_failure(state, None, policy, now=_NOW + timedelta(seconds=2))
    decision = evaluate_cooldown(state, policy, now=_NOW + timedelta(seconds=2))
    assert decision.outcome == COOLING
    assert FAILURE_THRESHOLD in decision.reason_codes


def test_failure_window_resets_a_stale_streak() -> None:
    policy = CooldownPolicy(allowed_fails=3, fail_window_s=600)
    state = record_failure(new_cooldown_state(), None, policy, now=_NOW)
    state = record_failure(state, None, policy, now=_NOW + timedelta(seconds=60))
    assert state.consecutive_failures == 2
    # Next failure lands outside the window — the streak starts over.
    late = _NOW + timedelta(seconds=60 + 601)
    state = record_failure(state, None, policy, now=late)
    assert state.consecutive_failures == 1
    assert evaluate_cooldown(state, policy, now=late).outcome == AVAILABLE


def test_success_clears_failures_and_cooldown() -> None:
    policy = CooldownPolicy()
    signal = parse_limit_signal("rate limit", now=_NOW, retry_after="120")
    assert signal is not None
    state = record_failure(new_cooldown_state(), signal, policy, now=_NOW)
    cleared = record_success(state)
    assert cleared.consecutive_failures == 0
    assert cleared.cooling_until is None
    assert evaluate_cooldown(cleared, policy, now=_NOW).outcome == AVAILABLE


def test_cooldown_expires_on_its_own() -> None:
    policy = CooldownPolicy()
    signal = parse_limit_signal("rate limit", now=_NOW, retry_after="120")
    assert signal is not None
    state = record_failure(new_cooldown_state(), signal, policy, now=_NOW)
    after = _NOW + timedelta(seconds=121)
    decision = evaluate_cooldown(state, policy, now=after)
    assert decision.outcome == AVAILABLE
    assert decision.remaining_seconds == 0


def test_decision_reports_remaining_seconds() -> None:
    policy = CooldownPolicy()
    signal = parse_limit_signal("rate limit", now=_NOW, retry_after="120")
    assert signal is not None
    state = record_failure(new_cooldown_state(), signal, policy, now=_NOW)
    decision = evaluate_cooldown(state, policy, now=_NOW + timedelta(seconds=20))
    assert decision.remaining_seconds == 100


# ── fail-closed ──────────────────────────────────────────────────────────────


def test_malformed_state_fails_closed_to_cooling() -> None:
    policy = CooldownPolicy(default_cooldown_s=300)
    decision = evaluate_cooldown(
        CooldownState(consecutive_failures=-1, cooling_until=None, last_failure_at=None),
        policy,
        now=_NOW,
    )
    assert decision.outcome == COOLING
    assert decision.reason_codes == (MALFORMED_COOLDOWN_INPUT,)
    assert decision.resume_at == _NOW + timedelta(seconds=300)


def test_malformed_policy_fails_closed_to_cooling() -> None:
    decision = evaluate_cooldown(new_cooldown_state(), CooldownPolicy(allowed_fails=0), now=_NOW)
    assert decision.outcome == COOLING
    assert decision.reason_codes == (MALFORMED_COOLDOWN_INPUT,)


def test_naive_cooling_until_fails_closed() -> None:
    decision = evaluate_cooldown(
        CooldownState(
            consecutive_failures=1,
            cooling_until=datetime(2026, 8, 31, 12, 0),  # noqa: DTZ001
            last_failure_at=None,
        ),
        CooldownPolicy(),
        now=_NOW,
    )
    assert decision.reason_codes == (MALFORMED_COOLDOWN_INPUT,)


def test_evaluate_rejects_naive_now() -> None:
    with pytest.raises(ValueError, match="tz-aware"):
        evaluate_cooldown(
            new_cooldown_state(),
            CooldownPolicy(),
            now=datetime(2026, 8, 31, 11, 0),  # noqa: DTZ001
        )


def test_equal_inputs_equal_decisions() -> None:
    policy = CooldownPolicy()
    state = record_failure(new_cooldown_state(), None, policy, now=_NOW)
    assert evaluate_cooldown(state, policy, now=_NOW) == evaluate_cooldown(state, policy, now=_NOW)
