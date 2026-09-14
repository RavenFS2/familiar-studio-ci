"""Tests for the turn-progress (monologue) kernel."""

from __future__ import annotations

import pytest

from omnigent.orchestration.turn_progress import (
    INVALID_THRESHOLD,
    MALFORMED_INPUT,
    MALFORMED_TRAIL,
    MARK_ACTION,
    MARK_REQUEST,
    MARK_RESPONSE,
    MONOLOGUE,
    MONOLOGUE_STREAK,
    PROGRESSING,
    evaluate_turn_progress,
    record_mark,
)

_R = MARK_REQUEST
_A = MARK_ACTION
_S = MARK_RESPONSE


# ── Recording ────────────────────────────────────────────────────────


def test_record_appends_and_leaves_the_input_untouched() -> None:
    trail = (_R, _S)
    grown = record_mark(trail, _A)
    assert grown == (_R, _S, _A)
    assert trail == (_R, _S)


def test_record_drops_the_oldest_beyond_the_limit() -> None:
    trail = record_mark((_R, _S, _S), _A, limit=3)
    assert trail == (_S, _S, _A)


def test_record_of_a_corrupt_trail_does_not_raise() -> None:
    """State can be anything; recording must never take the turn down."""
    assert record_mark(None, _S) == (_S,)
    assert record_mark("not a trail", _S) == (_S,)
    assert record_mark([_R, 7], _S) == (_R, 7, _S)


def test_record_rejects_an_unknown_mark() -> None:
    """The caller owns the vocabulary; a typo is a wiring bug, not data."""
    with pytest.raises(ValueError):
        record_mark((), "thinking")


def test_record_rejects_a_limit_below_one() -> None:
    with pytest.raises(ValueError):
        record_mark((), _S, limit=0)


# ── Evaluation ───────────────────────────────────────────────────────


def test_an_empty_trail_is_progressing() -> None:
    decision = evaluate_turn_progress(())
    assert decision.outcome == PROGRESSING
    assert decision.reason_codes == ()
    assert decision.monologue_streak == 0


def test_a_run_of_responses_at_the_threshold_is_a_monologue() -> None:
    decision = evaluate_turn_progress((_R, _S, _S, _S), monologue_threshold=3)
    assert decision.outcome == MONOLOGUE
    assert decision.reason_codes == (MONOLOGUE_STREAK,)
    assert decision.monologue_streak == 3


def test_one_response_short_of_the_threshold_is_progressing() -> None:
    decision = evaluate_turn_progress((_R, _S, _S), monologue_threshold=3)
    assert decision.outcome == PROGRESSING
    assert decision.monologue_streak == 2


def test_an_action_breaks_the_streak() -> None:
    decision = evaluate_turn_progress((_R, _S, _S, _A, _S), monologue_threshold=3)
    assert decision.outcome == PROGRESSING
    assert decision.monologue_streak == 1


def test_only_the_trailing_run_counts() -> None:
    """Three responses then work is an agent that got going, not a monologue."""
    decision = evaluate_turn_progress((_R, _S, _S, _S, _A), monologue_threshold=3)
    assert decision.outcome == PROGRESSING
    assert decision.monologue_streak == 0


def test_a_user_message_resets_the_window() -> None:
    """Talk before the user spoke is not this turn's monologue."""
    decision = evaluate_turn_progress((_S, _S, _S, _R, _S), monologue_threshold=3)
    assert decision.outcome == PROGRESSING
    assert decision.monologue_streak == 1
    assert decision.marks_since_request == 1


def test_a_trail_without_any_request_is_read_whole() -> None:
    decision = evaluate_turn_progress((_S, _S, _S), monologue_threshold=3)
    assert decision.outcome == MONOLOGUE
    assert decision.marks_since_request == 3


def test_only_the_last_request_bounds_the_window() -> None:
    decision = evaluate_turn_progress((_R, _S, _S, _R, _S, _S), monologue_threshold=3)
    assert decision.outcome == PROGRESSING
    assert decision.monologue_streak == 2


# ── Malformed input fails closed into its own outcome ────────────────


def test_a_foreign_entry_is_malformed() -> None:
    decision = evaluate_turn_progress((_R, "thinking", _S))
    assert decision.outcome == MALFORMED_INPUT
    assert decision.reason_codes == (MALFORMED_TRAIL,)


def test_a_non_string_entry_is_malformed() -> None:
    decision = evaluate_turn_progress((_R, 7, _S))
    assert decision.outcome == MALFORMED_INPUT
    assert decision.reason_codes == (MALFORMED_TRAIL,)


def test_a_non_sequence_trail_is_malformed() -> None:
    decision = evaluate_turn_progress(None)
    assert decision.outcome == MALFORMED_INPUT


def test_a_bare_string_is_not_a_trail() -> None:
    """A str is a sequence of characters; it must not read as marks."""
    decision = evaluate_turn_progress("response")
    assert decision.outcome == MALFORMED_INPUT


def test_a_threshold_below_one_is_malformed_not_always_stuck() -> None:
    decision = evaluate_turn_progress((_R, _S), monologue_threshold=0)
    assert decision.outcome == MALFORMED_INPUT
    assert decision.reason_codes == (INVALID_THRESHOLD,)


def test_the_kernel_never_raises_on_hostile_input() -> None:
    for trail in (None, 7, {"a": 1}, [object()], "", (None,)):
        assert evaluate_turn_progress(trail).outcome in {PROGRESSING, MALFORMED_INPUT}
