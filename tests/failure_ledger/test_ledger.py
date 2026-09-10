"""Tests for the append-only observation log."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.failure_ledger.ledger import (
    LEDGER_SCHEMA_VERSION,
    append_observations,
    observation_id,
    read_observations,
    sample_messages,
)
from omnigent.failure_ledger.mining import Observation, RawFailure, digest, observe

QUOTA = "inner executor error: You've hit your session limit · resets {clock} (UTC)"


def _obs(
    clock: str = "6:10pm", *, at: int = 1_788_000_000, origin: str = "chat.db:resp_1"
) -> Observation:
    return observe(
        RawFailure(
            source="execution",
            code="RuntimeError",
            message=QUOTA.format(clock=clock),
            occurred_at=at,
            origin=origin,
        )
    )


def test_missing_log_reads_as_empty_not_as_an_error(tmp_path: Path) -> None:
    result = read_observations(tmp_path / "never-written.jsonl")
    assert result.observations == ()
    assert result.skipped_lines == 0


def test_append_then_read_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    original = _obs()
    assert append_observations(path, [original]).appended == 1
    read = read_observations(path)
    assert read.observations == (original,)


def test_re_mining_the_same_occurrence_appends_nothing(tmp_path: Path) -> None:
    # The point of the whole design: a second run over an overlapping
    # window must not double the counts and promote the ledger to a
    # higher confidence tier on no new evidence.
    path = tmp_path / "obs.jsonl"
    batch = [_obs(at=1_788_000_000 + i, origin=f"chat.db:resp_{i}") for i in range(5)]
    first = append_observations(path, batch)
    second = append_observations(path, batch)
    assert (first.appended, first.skipped_duplicates) == (5, 0)
    assert (second.appended, second.skipped_duplicates) == (0, 5)
    entry = digest(read_observations(path).observations).entries[0]
    assert entry.count == 5


def test_duplicates_inside_one_batch_are_collapsed(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    same = _obs()
    result = append_observations(path, [same, same, same])
    assert (result.appended, result.skipped_duplicates) == (1, 2)


def test_the_same_failure_at_a_different_time_is_a_new_occurrence(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    append_observations(path, [_obs(at=1), _obs(at=2)])
    assert len(read_observations(path).observations) == 2


def test_appending_never_rewrites_existing_lines(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    append_observations(path, [_obs(at=1, origin="a")])
    first_bytes = path.read_bytes()
    append_observations(path, [_obs(at=2, origin="b")])
    assert path.read_bytes().startswith(first_bytes)


def test_every_line_is_one_json_object_with_a_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    append_observations(path, [_obs(at=1), _obs(at=2)])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    for line in lines:
        payload = json.loads(line)
        assert payload["schema_version"] == LEDGER_SCHEMA_VERSION
        assert len(payload["observation_id"]) == 64


def test_unreadable_lines_are_counted_not_repaired(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    append_observations(path, [_obs(at=1)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
        handle.write(json.dumps({"schema_version": 999, "fingerprint": "x"}) + "\n")
        handle.write(json.dumps({"schema_version": LEDGER_SCHEMA_VERSION}) + "\n")
    result = read_observations(path)
    assert len(result.observations) == 1
    assert result.skipped_lines == 3
    # The corrupt tail is still on disk: nothing silently healed it.
    assert "{not json" in path.read_text(encoding="utf-8")


def test_blank_lines_are_ignored_without_being_counted(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    append_observations(path, [_obs(at=1)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n\n")
    result = read_observations(path)
    assert len(result.observations) == 1
    assert result.skipped_lines == 0


def test_non_ascii_messages_survive_the_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "obs.jsonl"
    original = observe(
        RawFailure(
            source="execution",
            code="RuntimeError",
            message="сессия оборвалась · повтор",
            occurred_at=1,
            origin="chat.db:resp_x",
        )
    )
    append_observations(path, [original])
    assert read_observations(path).observations[0].sample_message == original.sample_message


def test_observation_id_spans_class_time_and_origin() -> None:
    base = _obs(at=1, origin="a")
    assert observation_id(base) == observation_id(_obs(at=1, origin="a"))
    assert observation_id(base) != observation_id(_obs(at=2, origin="a"))
    assert observation_id(base) != observation_id(_obs(at=1, origin="b"))


def test_sample_messages_exposes_the_raw_variants_behind_one_class(tmp_path: Path) -> None:
    # A reader checking whether normalization folded too much needs the
    # raw variants back.
    path = tmp_path / "obs.jsonl"
    append_observations(
        path,
        [
            _obs("6:10pm", at=1, origin="a"),
            _obs("11:50pm", at=2, origin="b"),
            _obs("6:10pm", at=3, origin="c"),
        ],
    )
    observations = read_observations(path).observations
    fingerprint = observations[0].fingerprint
    variants = sample_messages(observations, fingerprint)
    assert len(variants) == 2
    assert any("6:10pm" in item for item in variants)
    assert any("11:50pm" in item for item in variants)


def test_sample_messages_of_an_unknown_class_is_empty(tmp_path: Path) -> None:
    assert sample_messages((_obs(),), "not-a-fingerprint") == ()


def test_parent_directories_are_created(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "nested" / "obs.jsonl"
    assert append_observations(path, [_obs()]).appended == 1
    assert path.exists()
