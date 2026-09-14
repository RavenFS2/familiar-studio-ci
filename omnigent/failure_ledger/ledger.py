"""
The append-only observation log.

There is no update-in-place anywhere in this module, and no delete.
Mining appends observations; every count, window and confidence tier is
*derived* on read by :func:`omnigent.failure_ledger.mining.digest`. That
split is the whole persistence design: the thing on disk is a record of
what was seen, and the interesting numbers are a view over it, so a
count can never drift out of agreement with the observations behind it.

Re-mining is safe. Each observation carries an ``observation_id`` that
identifies one *occurrence* — its failure class, when it happened, and
where it came from — and :func:`append_observations` skips ids the log
already holds. Pointing the miner at the same store twice therefore
adds nothing the second time, instead of doubling every count and
promoting half the ledger to a higher confidence tier on no new
evidence.

The log is JSON Lines: one object per line, appended, never rewritten.
A line that cannot be parsed is skipped on read and counted, never
repaired in place — a corrupt tail must be visible, not silently
healed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from omnigent.failure_ledger.mining import Observation

#: Bumped only for a breaking change to the line schema. Lines carrying
#: an unknown version are skipped on read rather than guessed at.
LEDGER_SCHEMA_VERSION = 1

#: Documented default location. Nothing in this module writes here
#: unless a caller passes it explicitly: the CLI requires an explicit
#: ``--ledger`` path so that merely running the miner can never create
#: state inside a live runtime's data directory.
DEFAULT_LEDGER_RELATIVE_PATH = "failure_ledger/observations.jsonl"

_OBSERVATION_ID_DOMAIN = "omnigent.failure_ledger.observation.v1"


def observation_id(observation: Observation) -> str:
    """Identify one occurrence, for idempotent appends.

    Spans the failure class, the moment, and the provenance — the three
    things that together mean "this exact occurrence", so a re-mine of
    the same source recomputes the same id.

    :param observation: The mined observation.
    :returns: 64-char lowercase hex sha256 digest.
    """
    payload = "\x1f".join(
        (
            _OBSERVATION_ID_DOMAIN,
            observation.fingerprint,
            str(observation.occurred_at),
            observation.origin,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AppendResult:
    """Outcome of one :func:`append_observations` call.

    :param appended: Observations written.
    :param skipped_duplicates: Observations whose id the log already
        held. A large number here on a fresh mine is expected, not a
        warning: it means the window overlapped a previous run.
    """

    appended: int
    skipped_duplicates: int


@dataclass(frozen=True, slots=True)
class ReadResult:
    """Outcome of one :func:`read_observations` call.

    :param observations: Every readable observation, in file order.
    :param skipped_lines: Lines that were not a readable observation of
        a known schema version. Surfaced rather than swallowed.
    """

    observations: tuple[Observation, ...]
    skipped_lines: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", tuple(self.observations))


def _to_line(observation: Observation) -> str:
    payload = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "observation_id": observation_id(observation),
        "fingerprint": observation.fingerprint,
        "source": observation.source,
        "code": observation.code,
        "normalized_message": observation.normalized_message,
        "sample_message": observation.sample_message,
        "occurred_at": observation.occurred_at,
        "origin": observation.origin,
        "classified_nature": observation.classified_nature,
        "pattern_key": observation.pattern_key,
        "surface": observation.surface,
        "retry": observation.retry,
        "nature_hint": observation.nature_hint,
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def _from_line(line: str) -> Observation | None:
    try:
        payload = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != LEDGER_SCHEMA_VERSION:
        return None
    try:
        return Observation(
            fingerprint=str(payload["fingerprint"]),
            source=str(payload["source"]),
            code=str(payload["code"]),
            normalized_message=str(payload["normalized_message"]),
            sample_message=str(payload["sample_message"]),
            occurred_at=int(payload["occurred_at"]),
            origin=str(payload["origin"]),
            classified_nature=str(payload["classified_nature"]),
            pattern_key=str(payload["pattern_key"]),
            surface=str(payload["surface"]),
            retry=str(payload["retry"]),
            nature_hint=(
                None if payload.get("nature_hint") is None else str(payload["nature_hint"])
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


def read_observations(ledger_path: str | Path) -> ReadResult:
    """Read every observation from the log.

    :param ledger_path: Path to the JSONL log. A missing file is an
        empty log, not an error — the first mine has nothing to read.
    :returns: A :class:`ReadResult`.
    :raises OSError: When the file exists but cannot be read.
    """
    path = Path(ledger_path).expanduser()
    if not path.exists():
        return ReadResult(observations=(), skipped_lines=0)
    observations: list[Observation] = []
    skipped = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            parsed = _from_line(stripped)
            if parsed is None:
                skipped += 1
                continue
            observations.append(parsed)
    return ReadResult(observations=tuple(observations), skipped_lines=skipped)


def append_observations(
    ledger_path: str | Path,
    observations: Iterable[Observation],
) -> AppendResult:
    """Append observations the log does not already hold.

    :param ledger_path: Path to the JSONL log; parent directories are
        created if missing.
    :param observations: Observations to append, in any order.
    :returns: An :class:`AppendResult`.
    :raises OSError: When the log cannot be written.
    """
    path = Path(ledger_path).expanduser()
    known = {observation_id(item) for item in read_observations(path).observations}
    lines: list[str] = []
    duplicates = 0
    for item in observations:
        identity = observation_id(item)
        if identity in known:
            duplicates += 1
            continue
        # Guard against duplicates inside one batch too: two sources can
        # legitimately report the same occurrence.
        known.add(identity)
        lines.append(_to_line(item))
    if lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(f"{line}\n" for line in lines))
    return AppendResult(appended=len(lines), skipped_duplicates=duplicates)


def sample_messages(observations: Sequence[Observation], fingerprint: str) -> tuple[str, ...]:
    """Return the distinct raw messages recorded for one failure class.

    Useful when a reader wants to check that normalization folded the
    right things together: if the raw variants differ in something that
    matters, the fingerprint rule is too coarse.

    :param observations: Observations to search.
    :param fingerprint: The failure class of interest.
    :returns: Distinct raw messages, first-seen order.
    """
    seen: list[str] = []
    for item in observations:
        if item.fingerprint != fingerprint:
            continue
        if item.sample_message not in seen:
            seen.append(item.sample_message)
    return tuple(seen)
