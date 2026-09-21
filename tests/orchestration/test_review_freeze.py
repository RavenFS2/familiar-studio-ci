"""Tests for read-time review freezing (a verdict binds one exact SHA).

The delivery gate already refuses a review whose candidate digest has
moved — but only while it is evaluating. A receipt already written stays
READY_FOR_HUMAN_MERGE forever, and nothing re-checked it when the tree
moved afterwards. These tests are about that second moment: reading a
stored approval back out.
"""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.orchestration.artifact_bound_delivery_gate import (
    NOT_READY,
    READY_FOR_HUMAN_MERGE,
)
from omnigent.orchestration.review_freeze import (
    CURRENT_STATE_UNOBSERVED,
    MALFORMED_CURRENT_DIGEST,
    SUPERSEDED_BY_MUTATION,
    TARGET_MOVED_SINCE_REVIEW,
    is_receipt_stale,
)

_REVIEWED = "a" * 64
_TARGET = "b" * 64
_MOVED = "c" * 64


@dataclass(frozen=True)
class _Receipt:
    """The read-time shape of a stored delivery receipt."""

    reviewed_candidate_digest: str = _REVIEWED
    reviewed_target_digest: str = _TARGET
    outcome: str = READY_FOR_HUMAN_MERGE


def test_a_receipt_matching_the_current_artifacts_is_fresh() -> None:
    stale, codes = is_receipt_stale(_Receipt(), _REVIEWED, _TARGET)
    assert stale is False
    assert codes == ()


def test_a_candidate_that_moved_after_the_review_supersedes_the_verdict() -> None:
    """The exact failure: cleanup ran after the version went to review."""
    stale, codes = is_receipt_stale(_Receipt(), _MOVED, _TARGET)
    assert stale is True
    assert SUPERSEDED_BY_MUTATION in codes


def test_a_target_that_moved_after_the_review_is_reported_apart() -> None:
    stale, codes = is_receipt_stale(_Receipt(), _REVIEWED, _MOVED)
    assert stale is True
    assert TARGET_MOVED_SINCE_REVIEW in codes
    assert SUPERSEDED_BY_MUTATION not in codes


def test_both_kinds_of_drift_are_reported_together() -> None:
    stale, codes = is_receipt_stale(_Receipt(), _MOVED, _MOVED)
    assert stale is True
    assert codes == (SUPERSEDED_BY_MUTATION, TARGET_MOVED_SINCE_REVIEW)


def test_an_unobserved_current_state_is_said_out_loud_not_assumed_fresh() -> None:
    """Nothing was compared, so nothing may be claimed either way."""
    stale, codes = is_receipt_stale(_Receipt(), None, None)
    assert stale is False
    assert codes == (CURRENT_STATE_UNOBSERVED,)


def test_a_half_observed_state_checks_what_it_can_and_admits_the_rest() -> None:
    stale, codes = is_receipt_stale(_Receipt(), _MOVED, None)
    assert stale is True
    assert SUPERSEDED_BY_MUTATION in codes
    assert CURRENT_STATE_UNOBSERVED in codes


def test_an_unreadable_current_digest_fails_closed() -> None:
    """An unusable observation cannot confirm anything, so it refuses."""
    stale, codes = is_receipt_stale(_Receipt(), "not-a-digest", _TARGET)
    assert stale is True
    assert MALFORMED_CURRENT_DIGEST in codes


def test_a_receipt_that_was_never_ready_is_still_graded_for_drift() -> None:
    """Staleness is a fact about digests, not a second readiness verdict."""
    stale, codes = is_receipt_stale(_Receipt(outcome=NOT_READY), _MOVED, _TARGET)
    assert stale is True
    assert SUPERSEDED_BY_MUTATION in codes


def test_a_receipt_with_no_frozen_digest_cannot_be_confirmed_fresh() -> None:
    """A receipt that froze nothing has nothing to compare against."""
    stale, codes = is_receipt_stale(_Receipt(reviewed_candidate_digest=""), _REVIEWED, _TARGET)
    assert stale is True
    assert MALFORMED_CURRENT_DIGEST in codes
