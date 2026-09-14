"""Claude 5-hour billing-block reconstruction over native transcripts.

Claude subscriptions meter usage in rolling ~5-hour session windows;
hitting the window's limit kills every in-flight agent session with an
API-error refusal ("You've hit your session limit ...") — observed live
on this platform twice in one benchmark day, after the fact, from an
error string. This module rebuilds those windows *before* the wall:
group :class:`~omnigent.research.transcript_stats.UsageEvent` streams
into blocks (start = first activity floored to the UTC hour, length 5h;
a new block starts when activity lands past the current block's end),
then report the active block's elapsed share, burn rate, and projected
end-of-block usage so an orchestrator can throttle or reschedule heavy
work instead of discovering the limit as a corpse.

Block-reconstruction approach adapted from ccusage (MIT), which proved
the floored-hour + fixed-window model against real Claude Code
transcripts. Absolute token limits are account-tier-specific and NOT
modeled here — the output is activity/projection facts, not a verdict.

CLI: ``python -m omnigent.research.usage_blocks <file-or-dir> [now]``
prints JSON (events merged across every ``*.jsonl`` in a directory —
blocks are account-level, not per-session). Exit codes: 0 ok, 2 usage
error (HKUDS/CLI-Anything convention, Apache-2.0).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from omnigent.research.transcript_stats import UsageEvent, iter_usage_events

BLOCK_HOURS = 5

_BLOCK = timedelta(hours=BLOCK_HOURS)


def _parse_ts(value: str) -> datetime | None:
    """ISO-8601 → aware UTC datetime; unparsable/naive-hostile input → None."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _floor_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class UsageBlock:
    """One reconstructed 5-hour billing window."""

    start: str
    end: str
    first_event_at: str
    last_event_at: str
    events: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this block."""
        return {
            "start": self.start,
            "end": self.end,
            "first_event_at": self.first_event_at,
            "last_event_at": self.last_event_at,
            "events": self.events,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
        }


def assemble_blocks(events: list[UsageEvent]) -> list[UsageBlock]:
    """Group usage events into 5-hour blocks.

    Events are sorted by timestamp first (merged multi-session streams
    arrive interleaved); events with unparsable timestamps are dropped.
    A block starts at the first contributing event's UTC hour floor and
    spans exactly :data:`BLOCK_HOURS`; the next event at or past the end
    opens a new block floored to its own hour — the ccusage model.

    :param events: Usage events, any order.
    :returns: Blocks in chronological order (empty input → ``[]``).
    """
    stamped = sorted(
        (
            (moment, event)
            for event in events
            if (moment := _parse_ts(event.timestamp)) is not None
        ),
        key=lambda pair: pair[0],
    )
    blocks: list[UsageBlock] = []
    current: dict[str, Any] | None = None

    def _flush() -> None:
        if current is None:
            return
        blocks.append(
            UsageBlock(
                start=current["start"].isoformat(),
                end=(current["start"] + _BLOCK).isoformat(),
                first_event_at=current["first"].isoformat(),
                last_event_at=current["last"].isoformat(),
                events=current["events"],
                input_tokens=current["input"],
                output_tokens=current["output"],
                cache_read_tokens=current["cache_read"],
                cache_creation_tokens=current["cache_creation"],
            )
        )

    for moment, event in stamped:
        if current is None or moment >= current["start"] + _BLOCK:
            _flush()
            current = {
                "start": _floor_hour(moment),
                "first": moment,
                "last": moment,
                "events": 0,
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_creation": 0,
            }
        current["last"] = moment
        current["events"] += 1
        current["input"] += event.input_tokens
        current["output"] += event.output_tokens
        current["cache_read"] += event.cache_read_tokens
        current["cache_creation"] += event.cache_creation_tokens
    _flush()
    return blocks


def block_projection(block: UsageBlock, *, now: datetime) -> dict[str, Any]:
    """Activity math for one block at instant ``now``.

    For an active block (``start <= now < end``): elapsed share of the
    window, output-token burn rate per minute over the elapsed span,
    and a linear projection of output tokens at window end — the
    "will this pace hit the wall" primitive. For a finished block the
    projection equals the actuals.

    :param block: The block to examine.
    :param now: The evaluation instant (tz-aware; injectable for tests
        and for replaying history).
    :returns: JSON-serializable dict; ``active`` tells which case.
    """
    start = datetime.fromisoformat(block.start)
    end = datetime.fromisoformat(block.end)
    now_utc = now.astimezone(timezone.utc)
    active = start <= now_utc < end
    elapsed_s = (min(now_utc, end) - start).total_seconds()
    window_s = (end - start).total_seconds()
    burn_per_min = block.output_tokens / (elapsed_s / 60) if elapsed_s > 0 else 0.0
    projected = (
        int(block.output_tokens * (window_s / elapsed_s))
        if active and elapsed_s > 0
        else block.output_tokens
    )
    return {
        "active": active,
        "elapsed_share": round(min(elapsed_s / window_s, 1.0), 4),
        "remaining_seconds": max(int((end - now_utc).total_seconds()), 0) if active else 0,
        "output_burn_per_minute": round(burn_per_min, 2),
        "projected_output_tokens_at_end": projected,
    }


def collect_usage_events(target: str | Path) -> list[UsageEvent]:
    """Usage events from one transcript file or every ``*.jsonl`` in a dir.

    :param target: File or directory.
    :returns: Merged events (unsorted; :func:`assemble_blocks` sorts).
    """
    path = Path(target)
    if path.is_file():
        return iter_usage_events(path)
    events: list[UsageEvent] = []
    for candidate in sorted(path.glob("*.jsonl")):
        events.extend(iter_usage_events(candidate))
    return events


def main(argv: list[str]) -> int:
    """Print JSON blocks (+ active-block projection) for a file or dir.

    :param argv: ``[path]`` or ``[path, now_iso]`` — ``now`` defaults to
        the current UTC instant and exists so history can be replayed.
    :returns: 0 on success, 2 on usage error.
    """
    if len(argv) not in (1, 2):
        print(json.dumps({"error": "usage: usage_blocks <session.jsonl | directory> [now-iso]"}))
        return 2
    target = Path(argv[0])
    if not target.exists():
        print(json.dumps({"error": f"path not found: {target}"}))
        return 2
    if len(argv) == 2:
        now = _parse_ts(argv[1])
        if now is None:
            print(json.dumps({"error": f"unparsable now timestamp: {argv[1]}"}))
            return 2
    else:
        now = datetime.now(tz=timezone.utc)

    blocks = assemble_blocks(collect_usage_events(target))
    payload: dict[str, Any] = {
        "block_hours": BLOCK_HOURS,
        "count": len(blocks),
        "blocks": [b.to_dict() for b in blocks],
        "active_block": None,
    }
    if blocks:
        head = blocks[-1]
        projection = block_projection(head, now=now)
        if projection["active"]:
            payload["active_block"] = {**head.to_dict(), **projection}
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    import sys

    raise SystemExit(main(sys.argv[1:]))
