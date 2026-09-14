"""Tests for ledger-based candidate evaluation."""

from __future__ import annotations

from typing import Any, cast

import pytest

from omnigent.failure_ledger.evaluation import (
    BASELINE_WINDOW_EMPTY,
    BASELINE_WINDOW_TOO_SHORT,
    DEFAULT_MIN_HELD_OUT_SECONDS,
    EVIDENCE_KIND,
    FAIL,
    HELD_OUT_WINDOW_EMPTY,
    HELD_OUT_WINDOW_TOO_SHORT,
    INSUFFICIENT,
    MALFORMED_REQUEST,
    NEW_ESTABLISHED_FAILURE,
    PASS,
    SPLIT_HELD_OUT,
    TARGET_BASELINE_TOO_SPARSE,
    TARGET_NOT_DECLARED,
    TARGET_NOT_IN_BASELINE,
    TARGET_STILL_RECURRING,
    evaluate_candidate,
    split_at,
    to_evidence_ref,
)
from omnigent.failure_ledger.mining import Observation, RawFailure, fold, observe

DAY = 86400
CHANGE = 1_788_000_000

QUOTA = "inner executor error: You've hit your session limit · resets {clock} (UTC)"
OTHER = "inner executor error: Timeout waiting for ACP response"


def _obs(message: str, at: int, *, origin: str | None = None) -> Observation:
    return observe(
        RawFailure(
            source="execution",
            code="RuntimeError",
            message=message,
            occurred_at=at,
            origin=origin or f"chat.db:resp_{at}",
        )
    )


def _quota(at: int) -> Observation:
    # A different reset clock every time, exactly like the real corpus;
    # they all fold into one class.
    return _obs(QUOTA.format(clock=f"{1 + at % 12}:10pm"), at)


def _fingerprint(message: str) -> str:
    return _obs(message, CHANGE).fingerprint


QUOTA_FP = _fingerprint(QUOTA.format(clock="6:10pm"))
OTHER_FP = _fingerprint(OTHER)


# ── split ────────────────────────────────────────────────────────


def test_the_change_moment_belongs_to_the_held_out_side() -> None:
    # An observation at exactly changed_at happened with the change
    # already in force.
    baseline, held_out = split_at(
        [_quota(CHANGE - 1), _quota(CHANGE), _quota(CHANGE + 1)], changed_at=CHANGE
    )
    assert [item.occurred_at for item in baseline] == [CHANGE - 1]
    assert [item.occurred_at for item in held_out] == [CHANGE, CHANGE + 1]


def test_split_rejects_a_non_int_moment() -> None:
    with pytest.raises(TypeError):
        split_at([], changed_at=cast("int", "yesterday"))


# ── the answer the gate wants ────────────────────────────────────


def test_a_resolved_target_over_long_enough_windows_passes() -> None:
    baseline = [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    result = evaluate_candidate(
        baseline,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == PASS
    assert result.reason_codes == ()
    assert result.passed is True
    assert [item.fingerprint for item in result.resolved] == [QUOTA_FP]
    assert result.persisting == ()
    assert result.regressed == ()
    assert result.target is not None
    assert (result.target.baseline_count, result.target.held_out_count) == (8, 0)


def test_a_target_that_still_recurs_fails() -> None:
    observations = [
        *[_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        *[_quota(CHANGE + hour * 3600) for hour in range(6)],
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == FAIL
    assert TARGET_STILL_RECURRING in result.reason_codes
    assert result.passed is False


def test_recurrence_is_judged_as_a_rate_not_a_raw_count() -> None:
    # 8 occurrences over six days of baseline is 1.33/day; 2 over one
    # day after the change is 2.0/day. The count fell and the problem
    # got worse -- a raw-count comparison would call this a pass.
    observations = [
        *[_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        _quota(CHANGE + 3600),
        _quota(CHANGE + 7200),
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == FAIL
    assert TARGET_STILL_RECURRING in result.reason_codes
    assert result.target is not None
    assert result.target.baseline_count > result.target.held_out_count
    assert result.target.held_out_per_day is not None
    assert result.target.baseline_per_day is not None
    assert result.target.held_out_per_day > result.target.baseline_per_day


def test_a_genuine_rate_drop_passes_even_with_occurrences_left() -> None:
    # 8/day before, 0.33/day after: still happening, but nine times
    # rarer. That is what an improvement looks like.
    observations = [
        *[_quota(CHANGE - DAY * 2 + hour * 3600) for hour in range(16)],
        _quota(CHANGE + DAY * 3),
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 6,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == PASS
    assert result.target is not None
    assert result.target.held_out_count == 1


def test_a_new_established_class_after_the_change_fails() -> None:
    observations = [
        *[_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        *[_obs(OTHER, CHANGE + hour * 3600) for hour in range(6)],
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == FAIL
    assert NEW_ESTABLISHED_FAILURE in result.reason_codes
    assert [item.fingerprint for item in result.regressed] == [OTHER_FP]


def test_a_single_new_failure_is_not_yet_a_regression_verdict() -> None:
    # One occurrence of something new is noise, not a regression; it is
    # still reported so a reader can see it.
    observations = [
        *[_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        _obs(OTHER, CHANGE + 3600),
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == PASS
    assert NEW_ESTABLISHED_FAILURE not in result.reason_codes
    assert [item.fingerprint for item in result.regressed] == [OTHER_FP]


def test_persisting_classes_are_reported_separately() -> None:
    observations = [
        *[_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        _obs(OTHER, CHANGE - DAY),
        _obs(OTHER, CHANGE + DAY),
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert [item.fingerprint for item in result.persisting] == [OTHER_FP]
    assert [item.fingerprint for item in result.resolved] == [QUOTA_FP]


# ── thin evidence is not a pass ──────────────────────────────────


def test_a_short_held_out_window_is_insufficient_never_a_pass() -> None:
    # Ten minutes of quiet proves nothing.
    baseline = [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    result = evaluate_candidate(
        baseline,
        changed_at=CHANGE,
        now=CHANGE + 600,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == INSUFFICIENT
    assert HELD_OUT_WINDOW_TOO_SHORT in result.reason_codes
    assert HELD_OUT_WINDOW_EMPTY in result.reason_codes
    assert result.passed is False


def test_a_long_quiet_window_is_evidence_not_a_gap() -> None:
    # Emptiness only counts against the evaluation while the window is
    # also short; a week of silence is the finding.
    baseline = [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    result = evaluate_candidate(
        baseline,
        changed_at=CHANGE,
        now=CHANGE + DAY * 7,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == PASS
    assert HELD_OUT_WINDOW_EMPTY not in result.reason_codes
    assert result.held_out_observations == 0


def test_a_short_baseline_cannot_manufacture_an_improvement() -> None:
    # Two occurrences a second apart: measured as their own span the
    # baseline rate would be astronomical and anything after would look
    # like a fix. Measured to the change, the window is an hour and the
    # verdict is INSUFFICIENT.
    observations = [_quota(CHANGE - 3601), _quota(CHANGE - 3600)]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == INSUFFICIENT
    assert BASELINE_WINDOW_TOO_SHORT in result.reason_codes
    assert result.baseline_seconds == 3601


def test_an_empty_baseline_is_insufficient() -> None:
    result = evaluate_candidate([_quota(CHANGE + DAY)], changed_at=CHANGE, now=CHANGE + DAY * 3)
    assert result.verdict == INSUFFICIENT
    assert BASELINE_WINDOW_EMPTY in result.reason_codes


def test_a_target_absent_from_the_baseline_is_insufficient() -> None:
    baseline = [_obs(OTHER, CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    result = evaluate_candidate(
        baseline,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == INSUFFICIENT
    assert TARGET_NOT_IN_BASELINE in result.reason_codes


def test_thin_evidence_plus_a_real_regression_is_a_failure_not_a_shrug() -> None:
    observations = [
        _quota(CHANGE - 600),
        *[_obs(OTHER, CHANGE + minute * 60) for minute in range(6)],
    ]
    result = evaluate_candidate(
        observations, changed_at=CHANGE, now=CHANGE + 600, target_failure_fingerprint=QUOTA_FP
    )
    assert result.verdict == FAIL
    assert NEW_ESTABLISHED_FAILURE in result.reason_codes


def test_the_floor_is_configurable() -> None:
    baseline = [_quota(CHANGE - 7200 + step * 900) for step in range(5)]
    result = evaluate_candidate(
        baseline,
        changed_at=CHANGE,
        now=CHANGE + 3600,
        target_failure_fingerprint=QUOTA_FP,
        min_held_out_seconds=1800,
    )
    assert result.verdict == PASS
    assert DEFAULT_MIN_HELD_OUT_SECONDS > 1800


# ── window arithmetic ────────────────────────────────────────────


def test_the_held_out_window_is_measured_to_now_not_to_its_last_event() -> None:
    baseline = [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    result = evaluate_candidate(
        [*baseline, _obs(OTHER, CHANGE + 60)], changed_at=CHANGE, now=CHANGE + DAY * 5
    )
    assert result.held_out_seconds == DAY * 5


def test_the_baseline_window_is_measured_to_the_change() -> None:
    observations = [_quota(CHANGE - DAY * 4), _quota(CHANGE - DAY * 3)]
    result = evaluate_candidate(observations, changed_at=CHANGE, now=CHANGE + DAY * 2)
    assert result.baseline_seconds == DAY * 4


# ── fail closed ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "kwargs",
    [
        {"changed_at": "yesterday"},
        {"now": None},
        {"min_held_out_seconds": -1},
        {"min_held_out_seconds": True},
        {"target_failure_fingerprint": 7},
    ],
)
def test_a_malformed_request_is_insufficient_never_a_pass(kwargs: dict[str, Any]) -> None:
    call: dict[str, Any] = {
        "changed_at": CHANGE,
        "now": CHANGE + DAY * 3,
    }
    call.update(kwargs)
    result = evaluate_candidate([_quota(CHANGE - DAY)], **call)
    assert result.verdict == INSUFFICIENT
    assert result.reason_codes == (MALFORMED_REQUEST,)
    assert result.passed is False


def test_now_before_the_change_is_malformed() -> None:
    result = evaluate_candidate([_quota(CHANGE - DAY)], changed_at=CHANGE, now=CHANGE - DAY)
    assert result.reason_codes == (MALFORMED_REQUEST,)


def test_garbage_observations_never_raise() -> None:
    result = evaluate_candidate(
        cast("list[Observation]", ["not an observation"]),
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
    )
    assert result.verdict == INSUFFICIENT
    assert result.reason_codes == (MALFORMED_REQUEST,)


def test_reason_codes_follow_canonical_priority_order() -> None:
    observations = [
        _quota(CHANGE - 600),
        *[_obs(OTHER, CHANGE + minute * 60) for minute in range(6)],
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + 600,
        target_failure_fingerprint=_fingerprint("something never seen"),
    )
    assert list(result.reason_codes) == [
        HELD_OUT_WINDOW_TOO_SHORT,
        BASELINE_WINDOW_TOO_SHORT,
        TARGET_NOT_IN_BASELINE,
        NEW_ESTABLISHED_FAILURE,
    ]


# ── the interlock with the self-improvement gate ─────────────────


def test_evidence_ref_has_exactly_the_shape_the_gate_accepts() -> None:
    # The gate's checker kind requires kind / split / bound_fingerprint /
    # passed, and refuses evidence bound to another candidate. Keeping
    # this assertion literal is what keeps the two lanes interlocked.
    result = evaluate_candidate(
        [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)],
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=QUOTA_FP,
    )
    evidence = to_evidence_ref(result, candidate_fingerprint="c" * 64)
    assert set(evidence) == {"kind", "split", "bound_fingerprint", "passed"}
    assert evidence["kind"] == EVIDENCE_KIND
    assert evidence["split"] == SPLIT_HELD_OUT
    assert evidence["bound_fingerprint"] == "c" * 64
    assert evidence["passed"] is True
    assert isinstance(evidence["passed"], bool)


def test_evidence_is_bound_to_the_candidate_not_to_a_failure_class() -> None:
    result = evaluate_candidate(
        [_quota(CHANGE - DAY * 6)], changed_at=CHANGE, now=CHANGE + DAY * 3
    )
    evidence = to_evidence_ref(result, candidate_fingerprint="abc")
    assert evidence["bound_fingerprint"] == "abc"
    assert evidence["bound_fingerprint"] != QUOTA_FP


def test_an_insufficient_verdict_emits_failing_evidence() -> None:
    # The gate must see "not proven" as not passing, or INSUFFICIENT
    # becomes a way to launder a change through the audit.
    result = evaluate_candidate([], changed_at=CHANGE, now=CHANGE + 60)
    assert result.verdict == INSUFFICIENT
    assert to_evidence_ref(result, candidate_fingerprint="abc")["passed"] is False


def test_evidence_ref_rejects_a_non_string_candidate() -> None:
    result = evaluate_candidate([], changed_at=CHANGE, now=CHANGE + DAY)
    with pytest.raises(TypeError):
        to_evidence_ref(result, candidate_fingerprint=cast("str", 7))


# ── the corpus this runs on is the ledger's own ──────────────────


def test_evaluation_consumes_folded_ledger_classes() -> None:
    # Sanity: the fingerprints the evaluation reports are the same ones
    # `fold` reports, so a target copied out of a ledger report works.
    observations = [_quota(CHANGE - DAY * 6 + hour * 3600) for hour in range(8)]
    folded = fold(observations)
    assert len(folded) == 1
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 3,
        target_failure_fingerprint=folded[0].fingerprint,
    )
    assert result.verdict == PASS


# ── only an answered question can pass ───────────────────────────


def test_an_undeclared_target_cannot_pass() -> None:
    # The same failure at the same rate on both sides of the split. With
    # no target the evaluation has nothing to answer, and answering
    # "PASS" here would hand the gate evidence that the change helped.
    observations = [
        *[_quota(CHANGE - DAY * 5 + half * (DAY // 2)) for half in range(10)],
        *[_quota(CHANGE + half * (DAY // 2)) for half in range(10)],
    ]
    result = evaluate_candidate(observations, changed_at=CHANGE, now=CHANGE + DAY * 5)
    assert result.verdict == INSUFFICIENT
    assert TARGET_NOT_DECLARED in result.reason_codes
    assert result.passed is False
    assert result.resolved == ()


def test_undeclared_target_evidence_is_not_passing() -> None:
    observations = [_quota(CHANGE - DAY * 5 + day * DAY) for day in range(5)]
    result = evaluate_candidate(observations, changed_at=CHANGE, now=CHANGE + DAY * 5)
    assert to_evidence_ref(result, candidate_fingerprint="cafe1234")["passed"] is False


def test_a_rate_that_merely_drifted_down_is_still_recurring() -> None:
    # 6 occurrences over five days becoming 5 over five days is inside
    # the noise of counts this small; calling it a fix certifies drift.
    observations = [
        *[_quota(CHANGE - DAY * 5 + day * DAY) for day in range(5)],
        _quota(CHANGE - 3600),
        *[_quota(CHANGE + day * DAY) for day in range(5)],
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 5,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == FAIL
    assert TARGET_STILL_RECURRING in result.reason_codes
    assert result.target is not None
    assert (result.target.baseline_count, result.target.held_out_count) == (6, 5)


def test_halving_the_rate_is_enough_to_count_as_fixed() -> None:
    # The threshold is an effect size, not a wall: a rate cut well past
    # half still passes with occurrences left over.
    observations = [
        *[_quota(CHANGE - DAY * 5 + hour * 3600) for hour in range(20)],
        _quota(CHANGE + DAY),
        _quota(CHANGE + DAY * 2),
    ]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 5,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == PASS
    assert result.target is not None
    assert result.target.held_out_count == 2


def test_a_target_too_rare_in_the_baseline_cannot_be_claimed_fixed() -> None:
    # Four occurrences never made the class established, so its silence
    # afterwards is not evidence either. Unanswered, not failed.
    observations = [_quota(CHANGE - DAY * 5 + day * DAY) for day in range(4)]
    result = evaluate_candidate(
        observations,
        changed_at=CHANGE,
        now=CHANGE + DAY * 5,
        target_failure_fingerprint=QUOTA_FP,
    )
    assert result.verdict == INSUFFICIENT
    assert TARGET_BASELINE_TOO_SPARSE in result.reason_codes
    assert result.passed is False
