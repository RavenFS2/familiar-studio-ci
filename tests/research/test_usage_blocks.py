"""Tests for the 5-hour billing-block reconstruction (ccusage model)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from omnigent.research.transcript_stats import UsageEvent, iter_usage_events
from omnigent.research.usage_blocks import (
    assemble_blocks,
    block_projection,
    collect_usage_events,
    main,
)


def _event(ts: str, out: int = 100, inp: int = 10) -> UsageEvent:
    return UsageEvent(
        timestamp=ts,
        input_tokens=inp,
        output_tokens=out,
        cache_read_tokens=5,
        cache_creation_tokens=1,
    )


# ── assemble_blocks ──────────────────────────────────────────────────────────


def test_single_block_floors_start_to_the_hour_and_sums() -> None:
    blocks = assemble_blocks(
        [
            _event("2026-08-31T10:47:00+00:00", out=100),
            _event("2026-08-31T12:10:00+00:00", out=50),
        ]
    )
    assert len(blocks) == 1
    block = blocks[0]
    assert block.start == "2026-08-31T10:00:00+00:00"
    assert block.end == "2026-08-31T15:00:00+00:00"
    assert block.first_event_at == "2026-08-31T10:47:00+00:00"
    assert block.last_event_at == "2026-08-31T12:10:00+00:00"
    assert block.events == 2
    assert block.output_tokens == 150
    assert block.input_tokens == 20
    assert block.cache_read_tokens == 10


def test_event_past_block_end_opens_new_floored_block() -> None:
    blocks = assemble_blocks(
        [
            _event("2026-08-31T10:47:00+00:00"),
            # 15:00 is exactly the first block's end -> new block, floored
            # to its own hour.
            _event("2026-08-31T15:20:00+00:00"),
        ]
    )
    assert [b.start for b in blocks] == [
        "2026-08-31T10:00:00+00:00",
        "2026-08-31T15:00:00+00:00",
    ]


def test_unsorted_multi_session_events_are_merged_chronologically() -> None:
    # Interleaved sessions arrive unsorted; block math must not depend on
    # input order.
    blocks = assemble_blocks(
        [
            _event("2026-08-31T16:30:00+00:00", out=1),
            _event("2026-08-31T10:47:00+00:00", out=2),
            _event("2026-08-31T11:05:00+00:00", out=4),
        ]
    )
    assert len(blocks) == 2
    assert blocks[0].output_tokens == 6
    assert blocks[1].output_tokens == 1


def test_zulu_suffix_and_offset_timestamps_normalize_to_utc() -> None:
    blocks = assemble_blocks(
        [
            _event("2026-08-31T10:47:00Z"),
            _event("2026-08-31T13:47:00+03:00"),  # same instant as 10:47Z
        ]
    )
    assert len(blocks) == 1
    assert blocks[0].events == 2


def test_unparsable_timestamps_are_dropped_not_fatal() -> None:
    blocks = assemble_blocks([_event("not-a-time"), _event("2026-08-31T10:47:00Z", out=7)])
    assert len(blocks) == 1
    assert blocks[0].output_tokens == 7


def test_empty_input_yields_no_blocks() -> None:
    assert assemble_blocks([]) == []


# ── block_projection ─────────────────────────────────────────────────────────


def test_active_block_projection_math() -> None:
    (block,) = assemble_blocks([_event("2026-08-31T10:00:00+00:00", out=1000)])
    # One hour into a five-hour window: linear projection ×5, burn
    # 1000/60 per minute, 4h remaining.
    projection = block_projection(block, now=datetime(2026, 8, 31, 11, 0, tzinfo=timezone.utc))
    assert projection["active"] is True
    assert projection["elapsed_share"] == 0.2
    assert projection["remaining_seconds"] == 4 * 3600
    assert projection["projected_output_tokens_at_end"] == 5000
    assert projection["output_burn_per_minute"] == round(1000 / 60, 2)


def test_finished_block_projection_equals_actuals() -> None:
    (block,) = assemble_blocks([_event("2026-08-31T10:00:00+00:00", out=1000)])
    projection = block_projection(block, now=datetime(2026, 8, 31, 16, 0, tzinfo=timezone.utc))
    assert projection["active"] is False
    assert projection["projected_output_tokens_at_end"] == 1000
    assert projection["remaining_seconds"] == 0


# ── transcript integration + CLI ─────────────────────────────────────────────


def _assistant_line(ts: str, out: int) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "sessionId": "s1",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "model": "claude-opus-5",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": out},
            },
        }
    )


def test_iter_usage_events_reads_only_usage_carrying_assistant_lines(
    tmp_path: Path,
) -> None:
    session = tmp_path / "s.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "timestamp": "2026-08-31T10:00:00Z"}),
                _assistant_line("2026-08-31T10:01:00Z", out=42),
                json.dumps({"type": "assistant", "timestamp": "2026-08-31T10:02:00Z"}),
                "{broken",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    events = iter_usage_events(session)
    assert len(events) == 1
    assert events[0].output_tokens == 42


def test_collect_merges_directory_and_cli_reports_active_block(tmp_path: Path, capsys) -> None:
    (tmp_path / "a.jsonl").write_text(
        _assistant_line("2026-08-31T10:01:00Z", out=100) + "\n", encoding="utf-8"
    )
    (tmp_path / "b.jsonl").write_text(
        _assistant_line("2026-08-31T10:30:00Z", out=200) + "\n", encoding="utf-8"
    )
    events = collect_usage_events(tmp_path)
    assert len(events) == 2

    assert main([str(tmp_path), "2026-08-31T11:00:00Z"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["active_block"] is not None
    assert payload["active_block"]["output_tokens"] == 300

    # Same data replayed after the window: no active block.
    assert main([str(tmp_path), "2026-09-01T00:00:00Z"]) == 0
    later = json.loads(capsys.readouterr().out)
    assert later["active_block"] is None


def test_cli_usage_errors(tmp_path: Path, capsys) -> None:
    assert main([]) == 2
    capsys.readouterr()
    assert main([str(tmp_path / "missing")]) == 2
    capsys.readouterr()
    assert main([str(tmp_path), "not-a-time"]) == 2
    capsys.readouterr()
