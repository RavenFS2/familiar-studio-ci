"""Tests for the pure mining core: observe, fold, digest, prune."""

from __future__ import annotations

from typing import Any, cast

import pytest

from omnigent.failure_ledger.mining import (
    CONFIDENCE_EMERGING,
    CONFIDENCE_ESTABLISHED,
    CONFIDENCE_SINGLE,
    EMERGING_AT,
    ESTABLISHED_AT,
    MAX_ORIGIN_SAMPLES,
    LedgerEntry,
    RawFailure,
    confidence_for,
    digest,
    disambiguate_origins,
    fold,
    observe,
    prune,
)
from omnigent.failure_ledger.patterns import (
    RETRY_AFTER_RESET,
    SURFACE_PROVIDER_QUOTA,
    SURFACE_UNATTRIBUTED,
)
from omnigent.runtime.failure_classification import FailureNature

QUOTA = "inner executor error: You've hit your session limit · resets {clock} (UTC)"


def _raw(**overrides: Any) -> RawFailure:
    base: dict[str, Any] = {
        "source": "execution",
        "code": "RuntimeError",
        "message": QUOTA.format(clock="6:10pm"),
        "occurred_at": 1_788_000_000,
        "origin": "chat.db:resp_0001",
    }
    base.update(overrides)
    return RawFailure(**base)


# ── observe ──────────────────────────────────────────────────────


def test_observe_records_the_classifier_verdict_verbatim() -> None:
    # The durable record carries no tool_status, policy_action, or
    # exception, so the platform classifier cannot name it. The
    # observation says so instead of substituting the pattern's read.
    observation = observe(_raw())
    assert observation.classified_nature == FailureNature.UNKNOWN.value
    assert observation.surface == SURFACE_PROVIDER_QUOTA
    assert observation.retry == RETRY_AFTER_RESET
    assert observation.nature_hint is None


def test_observe_keeps_the_raw_message_as_the_sample() -> None:
    observation = observe(_raw())
    assert observation.sample_message == QUOTA.format(clock="6:10pm")
    assert "<time>" in observation.normalized_message


def test_observe_folds_clock_variants_to_one_fingerprint() -> None:
    left = observe(_raw(message=QUOTA.format(clock="6:10pm")))
    right = observe(_raw(message=QUOTA.format(clock="11:50pm")))
    assert left.fingerprint == right.fingerprint


def test_observe_passes_a_recognized_code_through_to_the_classifier() -> None:
    # A record whose code IS one the classifier knows must classify —
    # proof the call is real and not decorative.
    observation = observe(_raw(code="timeout", message="gateway gave up"))
    assert observation.classified_nature == FailureNature.TRANSIENT.value


def test_observe_does_not_map_exception_class_names_to_provider_codes() -> None:
    # Durable records carry "TimeoutError" (an exception class name)
    # while the classifier's transient set holds "timeout" (a provider
    # code). Silently bridging the two here would hide a real gap in
    # the taxonomy behind this module's own guesswork.
    observation = observe(_raw(code="TimeoutError", message="handshake gave up"))
    assert observation.classified_nature == FailureNature.UNKNOWN.value


def test_observe_rejects_a_non_int_timestamp() -> None:
    with pytest.raises(TypeError):
        observe(_raw(occurred_at="1788000000"))


# ── confidence ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("count", "tier"),
    [
        (1, CONFIDENCE_SINGLE),
        (EMERGING_AT, CONFIDENCE_EMERGING),
        (ESTABLISHED_AT - 1, CONFIDENCE_EMERGING),
        (ESTABLISHED_AT, CONFIDENCE_ESTABLISHED),
        (200, CONFIDENCE_ESTABLISHED),
    ],
)
def test_confidence_tiers(count: int, tier: str) -> None:
    assert confidence_for(count) == tier


def test_confidence_rejects_nonsense_counts() -> None:
    with pytest.raises(ValueError):
        confidence_for(0)
    with pytest.raises(TypeError):
        confidence_for(True)


# ── fold ─────────────────────────────────────────────────────────


def test_fold_counts_a_recurring_failure_once_with_its_count() -> None:
    observations = [
        observe(_raw(message=QUOTA.format(clock=f"{hour}:10pm"), occurred_at=1_788_000_000 + hour))
        for hour in range(1, 8)
    ]
    entries = fold(observations)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.count == 7
    assert entry.confidence == CONFIDENCE_ESTABLISHED
    assert entry.first_seen == 1_788_000_001
    assert entry.last_seen == 1_788_000_007


def test_fold_orders_loudest_first_then_newest() -> None:
    loud = [observe(_raw(occurred_at=1_788_000_000 + i)) for i in range(3)]
    quiet_old = observe(_raw(message="quiet old", occurred_at=1_788_000_100))
    quiet_new = observe(_raw(message="quiet new", occurred_at=1_788_000_200))
    entries = fold([quiet_old, *loud, quiet_new])
    assert [entry.count for entry in entries] == [3, 1, 1]
    assert entries[1].normalized_message == "quiet new"


def test_fold_is_order_independent() -> None:
    observations = [observe(_raw(occurred_at=1_788_000_000 + i)) for i in range(4)]
    assert fold(observations) == fold(list(reversed(observations)))


def test_fold_caps_origin_samples() -> None:
    observations = [
        observe(_raw(occurred_at=1_788_000_000 + i, origin=f"chat.db:resp_{i:04d}"))
        for i in range(MAX_ORIGIN_SAMPLES + 4)
    ]
    entry = fold(observations)[0]
    assert len(entry.origins) == MAX_ORIGIN_SAMPLES
    assert entry.origins[0] == "chat.db:resp_0000"


def test_fold_records_the_nature_distribution() -> None:
    observations = [
        observe(_raw(message="same text", code="RuntimeError", occurred_at=1)),
        observe(_raw(message="same text", code="RuntimeError", occurred_at=2)),
    ]
    entry = fold(observations)[0]
    assert entry.classified_natures == ((FailureNature.UNKNOWN.value, 2),)


def test_fold_of_nothing_is_nothing() -> None:
    assert fold([]) == ()


# ── digest ───────────────────────────────────────────────────────


def test_digest_reports_the_classifier_gap_and_pattern_coverage() -> None:
    observations = [
        observe(_raw(occurred_at=1_788_000_001)),
        observe(_raw(occurred_at=1_788_000_002)),
        observe(_raw(message="inner executor error: Internal error", occurred_at=1_788_000_003)),
    ]
    view = digest(observations)
    assert view.observation_count == 3
    assert view.window_start == 1_788_000_001
    assert view.window_end == 1_788_000_003
    # The one uninformative message is the only unattributed one.
    assert view.unattributed_count == 1
    assert view.classifier_unknown_count == 3
    assert dict(view.surfaces)[SURFACE_UNATTRIBUTED] == 1
    assert dict(view.surfaces)[SURFACE_PROVIDER_QUOTA] == 2


def test_empty_digest_has_no_fabricated_window() -> None:
    view = digest([])
    assert view.observation_count == 0
    assert view.window_start is None
    assert view.window_end is None
    assert view.entries == ()


# ── prune ────────────────────────────────────────────────────────


def _entries() -> tuple[LedgerEntry, ...]:
    old = [observe(_raw(message="old loud", occurred_at=1_000 + i)) for i in range(6)]
    recent = [observe(_raw(message="recent quiet", occurred_at=900_000))]
    return fold([*old, *recent])


def test_prune_drops_stale_classes_by_last_seen() -> None:
    kept = prune(_entries(), now=1_000_000, max_age_seconds=200_000)
    assert [entry.normalized_message for entry in kept] == ["recent quiet"]


def test_prune_drops_thin_classes_by_count() -> None:
    kept = prune(_entries(), now=1_000_000, min_count=2)
    assert [entry.normalized_message for entry in kept] == ["old loud"]


def test_prune_keeps_everything_by_default() -> None:
    assert len(prune(_entries(), now=1_000_000)) == 2


def test_prune_measures_age_from_last_seen_not_first() -> None:
    # A class first seen long ago but still firing today is current.
    long_lived = fold(
        [
            observe(_raw(message="long lived", occurred_at=1_000)),
            observe(_raw(message="long lived", occurred_at=999_999)),
        ]
    )
    assert len(prune(long_lived, now=1_000_000, max_age_seconds=100)) == 1


def test_prune_rejects_nonsense_bounds() -> None:
    entries = _entries()
    with pytest.raises(TypeError):
        prune(entries, now=cast("int", "now"))
    with pytest.raises(ValueError):
        prune(entries, now=1, min_count=0)
    with pytest.raises(ValueError):
        prune(entries, now=1, max_age_seconds=-1)


def test_disambiguation_leaves_the_first_occurrence_untouched() -> None:
    # Ids already written to a ledger must keep their value, or the next
    # mine would re-append every observation under a new identity.
    raws = [
        RawFailure(
            source="execution",
            code="RuntimeError",
            message="boom",
            occurred_at=100,
            origin="chat.db:resp_1",
        )
    ] * 3

    origins = [item.origin for item in disambiguate_origins(raws)]

    assert origins == ["chat.db:resp_1", "chat.db:resp_1#2", "chat.db:resp_1#3"]


def test_disambiguation_leaves_distinguishable_records_alone() -> None:
    raws = [
        RawFailure(
            source="execution",
            code="RuntimeError",
            message="boom",
            occurred_at=at,
            origin="chat.db:resp_1",
        )
        for at in (100, 101)
    ]

    assert [item.origin for item in disambiguate_origins(raws)] == ["chat.db:resp_1"] * 2
