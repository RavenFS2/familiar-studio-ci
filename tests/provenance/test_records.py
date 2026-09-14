"""Tests for the canonical digest and the record's stored shape.

The digest is the whole contract between the recorder and the verifier:
they run at different times, in different processes, from different
inputs (a live payload versus a stored string). These tests pin the rule
that makes the two comparable, and pin the record's tolerance for
garbage — the ledger shares a key/value store with other policies, so an
unparsable entry has to become a *reported fact*, never an exception.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from omnigent.provenance.records import (
    DIGEST_ALGORITHM,
    RECORD_VERSION,
    ToolResultRecord,
    canonical_text,
    digest_payload,
    digest_text,
)

# ── canonical_text / digest_payload ─────────────────────────────────────────


def test_a_string_payload_is_hashed_verbatim() -> None:
    """A ``str`` result hashes as its own UTF-8 bytes, with no reframing.

    This is the case for every locally dispatched tool, and it is what
    makes the verifier's primary candidate — the digest of the stored
    ``output`` string — the one that normally matches.
    """
    payload = "uid=0(root) gid=0(root)"
    text, kind = canonical_text(payload)

    assert text == payload
    assert kind == "text"
    digest, kind, size = digest_payload(payload)
    assert digest == hashlib.sha256(payload.encode("utf-8")).hexdigest()
    assert size == len(payload.encode("utf-8"))


def test_non_ascii_output_is_measured_in_bytes_not_characters() -> None:
    """``output_bytes`` counts UTF-8 bytes, so it corroborates truncation."""
    _digest, _kind, size = digest_payload("привет")

    assert size == 12


def test_object_payloads_hash_independently_of_key_order() -> None:
    """Two dicts differing only in key order produce one digest.

    Without this, a result that arrived as a parsed object could never be
    matched back to its serialized form in the transcript.
    """
    first, kind_first = canonical_text({"b": 1, "a": 2})
    second, kind_second = canonical_text({"a": 2, "b": 1})

    assert first == second == '{"a":2,"b":1}'
    assert kind_first == kind_second == "json"


def test_a_payload_that_is_not_json_is_recorded_as_opaque() -> None:
    """A non-serializable payload still yields a record, labelled honestly.

    Dropping the record would be worse: a missing record reads as a
    forgery later. ``opaque`` says the digest is not reproducible instead
    of pretending it is.
    """
    _text, kind = canonical_text(object())

    assert kind == "opaque"


def test_digest_text_matches_digest_payload_for_strings() -> None:
    """The verifier's helper and the recorder's agree on the same bytes."""
    digest, _kind, _size = digest_payload('{"a":1}')

    assert digest_text('{"a":1}') == digest


# ── ToolResultRecord ────────────────────────────────────────────────────────


def test_observe_stamps_the_digest_and_the_observation_time() -> None:
    """``observe`` builds a complete record from a live payload."""
    record = ToolResultRecord.observe(
        payload="hello",
        tool="sys_os_shell",
        call_id="call_abc",
        harness="codex-native",
        model="claude-opus-5",
        now=1_756_000_000,
    )

    assert record.digest == hashlib.sha256(b"hello").hexdigest()
    assert record.payload_kind == "text"
    assert record.output_bytes == 5
    assert record.observed_at == 1_756_000_000
    assert record.version == RECORD_VERSION
    assert record.algorithm == DIGEST_ALGORITHM


def test_stored_shape_omits_absent_fields() -> None:
    """Optional fields are dropped, not stored as ``None``.

    Every record is persisted into one compressed column shared with the
    rest of session state; empty keys are pure overhead.
    """
    value = ToolResultRecord.observe(payload="x", tool=None, now=1).to_state_value()

    assert set(value) == {"v", "algo", "d", "k", "n", "at"}


def test_a_record_round_trips_through_the_stored_shape() -> None:
    """Parsing a stored record reproduces the original."""
    original = ToolResultRecord.observe(
        payload={"documentId": "1New"},
        tool="mcp__google__docs_document_create",
        call_id="call_xyz",
        harness=None,
        model="gpt-5",
        now=1_756_000_001,
    )

    parsed = ToolResultRecord.from_state_value(original.to_state_value())

    assert parsed == original


def test_the_stored_shape_is_json_serializable() -> None:
    """State updates must survive ``json.dumps`` — the column is JSON."""
    value = ToolResultRecord.observe(payload="x", tool="t", now=1).to_state_value()

    assert json.loads(json.dumps(value)) == value


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ("not a dict", "a bare string is not a record"),
        ({}, "no digest"),
        ({"v": 1, "k": "text"}, "digest missing"),
        ({"v": 1, "d": "abc", "k": "unknown"}, "unknown payload kind"),
        ({"v": 99, "d": "abc", "k": "text"}, "future record version"),
        ({"d": "abc", "k": "text"}, "no version at all"),
        ({"v": 1, "d": "", "k": "text"}, "empty digest"),
    ],
)
def test_unparsable_entries_return_none_rather_than_raising(entry: object, why: str) -> None:
    """A bad entry is a fact to count, not an exception to propagate.

    The ledger's consistency check turns each of these into a visible
    inconsistency, which is the honest outcome: records were lost, so
    nothing may be called unprovenanced.
    """
    assert ToolResultRecord.from_state_value(entry) is None, why


def test_a_record_missing_optional_numerics_parses_with_sentinels() -> None:
    """Absent size/timestamp parse to sentinels instead of failing.

    The digest is what verification needs; the corroborating fields are
    not worth discarding a record over.
    """
    parsed = ToolResultRecord.from_state_value({"v": 1, "d": "abc", "k": "text"})

    assert parsed is not None
    assert parsed.output_bytes == -1
    assert parsed.observed_at == 0
