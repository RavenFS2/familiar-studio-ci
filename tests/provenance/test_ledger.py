"""Tests for the ledger: what gets written, and when it stops being trustworthy.

Two properties carry the whole design and are pinned here:

- the ledger *announces itself* (the attestation), so "no recorder ran"
  can never be mistaken for "nothing suspicious";
- the cap *counts what it drops*, so an aged-out record degrades a later
  verdict to undecidable instead of manufacturing a forgery.
"""

from __future__ import annotations

import pytest

from omnigent.provenance.ledger import (
    ATTESTATION_KEY,
    COUNT_KEY,
    DEFAULT_MAX_RECORDS,
    ERRORS_KEY,
    PRUNED_KEY,
    RECORDS_KEY,
    open_attestation,
    read_ledger,
    state_updates_for_record,
)
from omnigent.provenance.records import ToolResultRecord

_RECORDER = "tests.provenance.recorder"


def _record(payload: str, *, now: int = 1) -> ToolResultRecord:
    """
    Build a record for *payload*.

    :param payload: Output text to observe.
    :param now: Observation timestamp.
    :returns: The record.
    """
    return ToolResultRecord.observe(payload=payload, tool="sys_os_shell", now=now)


def _apply(state: dict[str, object], updates: list[dict[str, object]]) -> None:
    """
    Apply state updates the way the policy engine does.

    Mirrors :func:`omnigent.runtime.policies.engine._apply_one` for the
    three actions this package emits, so ledger tests can build a real
    accumulated state without standing up an engine. The engine's own
    implementation is exercised end-to-end in
    ``tests/policies/builtins/test_tool_provenance.py``.

    :param state: Mutable session state.
    :param updates: Updates in emission order.
    """
    for update in updates:
        key = str(update["key"])
        action = update["action"]
        if action == "set":
            state[key] = update["value"]
        elif action == "increment":
            current = state.get(key, 0)
            assert isinstance(current, int)
            assert isinstance(update["value"], int)
            state[key] = current + update["value"]
        elif action == "append":
            existing = state.setdefault(key, [])
            assert isinstance(existing, list)
            existing.append(update["value"])
        else:  # pragma: no cover - the package emits no other action
            raise AssertionError(f"unexpected action {action!r}")


# ── read_ledger ─────────────────────────────────────────────────────────────


def test_an_empty_state_is_unattested_and_not_consistent() -> None:
    """No recorder ever ran: nothing may be concluded from this ledger.

    ``consistent`` is False rather than True because there is no counter
    to agree with — treating "absent" as "consistent and empty" is the
    exact mistake that turns a missing control into a passing check.
    """
    ledger = read_ledger({})

    assert not ledger.attested
    assert not ledger.consistent
    assert ledger.records == ()
    assert ledger.count is None
    assert ledger.pruned == 0


def test_a_non_mapping_state_reads_as_an_empty_unattested_ledger() -> None:
    """Session state of the wrong type does not crash verification."""
    ledger = read_ledger("not a mapping")

    assert not ledger.attested
    assert ledger.records == ()


def test_a_freshly_written_ledger_is_attested_and_consistent() -> None:
    """One recorded result yields an attested, self-consistent ledger."""
    state: dict[str, object] = {}
    record = _record("hello")
    _apply(state, state_updates_for_record(record, state, recorder=_RECORDER))

    ledger = read_ledger(state)

    assert ledger.attested
    assert ledger.consistent
    assert ledger.count == 1
    assert [entry.digest for entry in ledger.records] == [record.digest]


def test_a_dropped_record_makes_the_ledger_inconsistent() -> None:
    """Deleting an entry while the counter stands is detected.

    This is the only integrity signal the store can honestly provide, and
    it is enough: the verifier refuses to call anything unprovenanced
    against a ledger that disagrees with itself.
    """
    state: dict[str, object] = {}
    _apply(state, state_updates_for_record(_record("a"), state, recorder=_RECORDER))
    _apply(state, state_updates_for_record(_record("b"), state, recorder=_RECORDER))
    records = state[RECORDS_KEY]
    assert isinstance(records, list)
    records.pop(0)

    ledger = read_ledger(state)

    assert ledger.count == 2
    assert len(ledger.records) == 1
    assert not ledger.consistent


def test_malformed_entries_are_counted_toward_consistency() -> None:
    """An unparsable entry keeps the ledger consistent but visibly degraded.

    The record was written; only its content is unreadable. Counting it
    keeps the counter honest while ``malformed`` reports the damage.
    """
    state: dict[str, object] = {}
    _apply(state, state_updates_for_record(_record("a"), state, recorder=_RECORDER))
    records = state[RECORDS_KEY]
    assert isinstance(records, list)
    records[0] = {"v": 1, "d": "", "k": "text"}

    ledger = read_ledger(state)

    assert ledger.malformed == 1
    assert ledger.records == ()
    assert ledger.consistent


def test_a_records_key_of_the_wrong_type_counts_as_one_malformed_entry() -> None:
    """Something else wrote our key: reported, not ignored."""
    ledger = read_ledger({ATTESTATION_KEY: {}, RECORDS_KEY: "clobbered", COUNT_KEY: 1})

    assert ledger.malformed == 1
    assert ledger.consistent


def test_a_boolean_counter_is_not_read_as_a_number() -> None:
    """``True`` is an ``int`` in Python; it is not a record count."""
    ledger = read_ledger({ATTESTATION_KEY: {}, COUNT_KEY: True})

    assert ledger.count is None
    assert not ledger.consistent


def test_the_recorder_error_counter_is_read_and_marks_a_gap() -> None:
    """The recorder writes this key on failure; the ledger must read it.

    It was written and ignored once, which meant a recorder outage would
    have surfaced as fabricated outputs.
    """
    ledger = read_ledger({ATTESTATION_KEY: {}, COUNT_KEY: 0, ERRORS_KEY: 3})

    assert ledger.errors == 3
    assert ledger.has_gaps
    assert ledger.consistent


@pytest.mark.parametrize("value", [True, "3", None, -5, 2.5])
def test_counters_reject_values_that_are_not_plain_counts(value: object) -> None:
    """Corruption under a counter key reads as zero, never as a count."""
    ledger = read_ledger({ATTESTATION_KEY: {}, COUNT_KEY: 0, ERRORS_KEY: value})

    assert ledger.errors == 0


def test_a_clean_ledger_reports_no_gaps() -> None:
    """No pruning and no failures means absence is meaningful."""
    state: dict[str, object] = {}
    _apply(state, state_updates_for_record(_record("a"), state, recorder=_RECORDER))

    assert not read_ledger(state).has_gaps


def test_find_returns_the_newest_record_for_a_repeated_digest() -> None:
    """Identical outputs are legitimate; the newest observation wins."""
    state: dict[str, object] = {}
    _apply(state, state_updates_for_record(_record("same", now=10), state, recorder=_RECORDER))
    _apply(state, state_updates_for_record(_record("same", now=20), state, recorder=_RECORDER))

    ledger = read_ledger(state)
    found = ledger.find(_record("same").digest)

    assert found is not None
    assert found.observed_at == 20


# ── state_updates_for_record ────────────────────────────────────────────────


def test_the_first_record_opens_the_ledger_before_appending() -> None:
    """Attestation is written first, then the record, then the counter."""
    updates = state_updates_for_record(_record("a"), {}, recorder=_RECORDER)

    assert [(u["key"], u["action"]) for u in updates] == [
        (ATTESTATION_KEY, "set"),
        (RECORDS_KEY, "append"),
        (COUNT_KEY, "increment"),
    ]
    attestation = updates[0]["value"]
    assert isinstance(attestation, dict)
    assert attestation["recorder"] == _RECORDER
    assert attestation["max_records"] == DEFAULT_MAX_RECORDS


def test_later_records_do_not_rewrite_the_attestation() -> None:
    """The opening record is written once per conversation."""
    state: dict[str, object] = {}
    _apply(state, state_updates_for_record(_record("a"), state, recorder=_RECORDER))

    updates = state_updates_for_record(_record("b"), state, recorder=_RECORDER)

    assert [u["key"] for u in updates] == [RECORDS_KEY, COUNT_KEY]


def test_a_clobbered_attestation_is_reopened() -> None:
    """If the key is present but not an object, the ledger reopens it.

    Otherwise the ledger would stay permanently unattested — every later
    verification undecidable — because of one bad write.
    """
    updates = state_updates_for_record(
        _record("a"),
        {ATTESTATION_KEY: "clobbered"},
        recorder=_RECORDER,
    )

    assert updates[0]["key"] == ATTESTATION_KEY
    assert updates[0]["action"] == "set"


def test_reaching_the_cap_rewrites_the_tail_and_counts_the_drop() -> None:
    """At the cap the oldest record is dropped and the loss is recorded."""
    state: dict[str, object] = {}
    for index in range(3):
        _apply(
            state,
            state_updates_for_record(
                _record(f"out-{index}", now=index),
                state,
                recorder=_RECORDER,
                max_records=3,
            ),
        )

    updates = state_updates_for_record(
        _record("out-3", now=3),
        state,
        recorder=_RECORDER,
        max_records=3,
    )
    _apply(state, updates)
    ledger = read_ledger(state)

    assert [(u["key"], u["action"]) for u in updates] == [
        (RECORDS_KEY, "set"),
        (PRUNED_KEY, "increment"),
        (COUNT_KEY, "increment"),
    ]
    assert len(ledger.records) == 3
    assert ledger.pruned == 1
    assert ledger.count == 4
    assert ledger.consistent
    # The oldest observation is the one that went.
    assert [entry.observed_at for entry in ledger.records] == [1, 2, 3]


def test_a_cap_of_one_keeps_only_the_newest_record() -> None:
    """``max_records=1`` must not degenerate into "keep everything".

    Slicing with a zero-length tail is the classic off-by-one here
    (``xs[-0:]`` is all of ``xs``), so the boundary is pinned.
    """
    state: dict[str, object] = {}
    for index in range(3):
        _apply(
            state,
            state_updates_for_record(
                _record(f"out-{index}", now=index),
                state,
                recorder=_RECORDER,
                max_records=1,
            ),
        )

    ledger = read_ledger(state)

    assert len(ledger.records) == 1
    assert ledger.records[0].observed_at == 2
    assert ledger.pruned == 2
    assert ledger.count == 3
    assert ledger.consistent


def test_a_cap_below_one_is_refused() -> None:
    """A zero cap would record nothing while the attestation claimed a recorder."""
    with pytest.raises(ValueError, match="max_records must be >= 1"):
        state_updates_for_record(_record("a"), {}, recorder=_RECORDER, max_records=0)


def test_open_attestation_records_the_configured_cap() -> None:
    """The attestation carries what the recorder was configured with."""
    attestation = open_attestation(recorder=_RECORDER, max_records=7, now=42)

    assert attestation["recorder"] == _RECORDER
    assert attestation["max_records"] == 7
    assert attestation["opened_at"] == 42
