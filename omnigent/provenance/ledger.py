"""The ledger: provenance records kept in the conversation's session state.

Why session state and not a file
--------------------------------

The record has to be somewhere the model cannot write and the platform
already persists per conversation. ``session_state`` is exactly that: a
compressed column on the conversation row
(``db_models.SqlConversation.session_state``), mutated only through the
engine's ``StateUpdate`` operations, and — checked, not assumed — never
folded into the model's prompt. Its ``append`` and ``increment`` actions
are really implemented in
:func:`omnigent.runtime.policies.engine._apply_one` and the resulting
snapshot is persisted by
:meth:`omnigent.runtime.policies.engine.PolicyEngine.apply_state_updates`,
so append-only ordering and the record count are maintained by the engine
rather than by a convention this package would have to police.

A file-backed ledger was the other candidate and lost on identity: the
policy event carries no ``conversation_id`` (its ``context`` is
``actor``/``harness``/``labels``/``model``/``usage``…), so a per-session
path could not be derived at the recording site without reaching outside
the declared seam.

Integrity without a hash chain
------------------------------

Records are appended by whichever evaluation observes a result, and
several tool results can be in flight in one turn, so a hash chain would
fork. Instead the count is bumped with ``increment`` — race-safe in a way
a chain is not — and the ledger is *inconsistent* whenever the count and
the stored entries disagree. That detects a dropped, deleted or
unparsable record without pretending to a stronger guarantee than the
store provides.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from omnigent.policies.schema import StateUpdateEntry
from omnigent.provenance.records import (
    DIGEST_ALGORITHM,
    RECORD_VERSION,
    ToolResultRecord,
)

# ``session_state`` keys owned by this package. Public: a reviewer reads
# them straight out of the conversation row, and the CLI names them in
# its output.
ATTESTATION_KEY = "tool_provenance.attestation"
RECORDS_KEY = "tool_provenance.records"
COUNT_KEY = "tool_provenance.count"
PRUNED_KEY = "tool_provenance.pruned"
# Evaluations the recorder could not turn into a record. Written by the
# recorder's own failure path, read here: a recorder that failed N times
# left N tool results unaccounted for through no fault of anyone's, so a
# later miss must degrade to undecidable exactly as a pruned one does.
ERRORS_KEY = "tool_provenance.errors"

# Default cap on stored records per conversation. Records are ~110 bytes
# of JSON each before zstd, so the default bounds the column at roughly
# 110 KB raw for a very long session. Reaching the cap does not lose the
# signal: the oldest entries are dropped and counted in
# ``tool_provenance.pruned``, which turns a later miss into "undecidable"
# instead of "unprovenanced".
DEFAULT_MAX_RECORDS = 1000


def open_attestation(
    *,
    recorder: str,
    max_records: int,
    now: int | None = None,
) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Build the ledger-opening attestation for a conversation.

    Its only job is to make "the recorder never ran here" distinguishable
    from "the recorder ran and saw nothing suspicious". Verification of a
    conversation without this key is undecidable, never clean.

    :param recorder: Dotted path of the recording policy, e.g.
        ``"omnigent.policies.builtins.tool_provenance.tool_result_provenance_recorder"``.
    :param max_records: The cap the recorder was configured with.
    :param now: Override for the timestamp (tests).
    :returns: The attestation dict stored under :data:`ATTESTATION_KEY`.
    """
    return {
        "v": RECORD_VERSION,
        "algo": DIGEST_ALGORITHM,
        "recorder": recorder,
        "max_records": max_records,
        "opened_at": int(time.time()) if now is None else now,
    }


@dataclass(frozen=True)
class LedgerView:
    """
    A parsed, read-only view of one conversation's provenance ledger.

    :param attestation: The opening attestation, or ``None`` when the
        recorder never wrote to this conversation.
    :param records: Successfully parsed records, oldest first.
    :param malformed: Number of stored entries that did not parse as a
        record of the current version.
    :param count: The engine-maintained record counter, or ``None`` when
        the key is absent or not an integer.
    :param pruned: Number of records dropped by the cap.
    :param errors: Number of tool results the recorder failed to record.
    """

    attestation: dict[str, Any] | None  # type: ignore[explicit-any]
    records: tuple[ToolResultRecord, ...]
    malformed: int
    count: int | None
    pruned: int
    errors: int = 0

    @property
    def has_gaps(self) -> bool:
        """
        Whether the ledger is known to be missing records.

        ``True`` when the cap dropped entries or the recorder failed on
        some evaluations. Either way the ledger no longer covers every
        result, so a miss proves nothing and must not be reported as a
        fabrication.
        """
        return self.pruned > 0 or self.errors > 0

    @property
    def attested(self) -> bool:
        """Whether the recorder opened a ledger for this conversation."""
        return self.attestation is not None

    @property
    def consistent(self) -> bool:
        """
        Whether the counter agrees with what is stored.

        ``False`` means entries were lost, deleted or corrupted between
        the increment and the read — the ledger cannot be used to call
        anything unprovenanced, only to report the inconsistency.
        """
        if self.count is None:
            return False
        return self.count == len(self.records) + self.malformed + self.pruned

    @property
    def digests(self) -> frozenset[str]:
        """Every digest the ledger holds, for O(1) membership tests."""
        return frozenset(record.digest for record in self.records)

    def covers_tool(self, tool: str) -> bool:
        """
        Whether the ledger holds at least one record for *tool*.

        A tool with no records at all is evidence about *coverage*, not
        about the output in hand: the ``TOOL_RESULT`` phase does not run
        on every dispatch path, so a whole tool being absent most likely
        means the recorder never sees it here.

        :param tool: Tool name from the transcript, e.g.
            ``"sys_os_shell"``.
        :returns: ``True`` when some record names this tool.
        """
        return any(record.tool == tool for record in self.records)

    def find(self, digest: str, tool: str | None = None) -> ToolResultRecord | None:
        """
        Return the newest record carrying *digest*, if any.

        When *tool* is given the search is scoped to it, because a digest
        alone launders provenance across tools: short and repeated
        outputs (an empty string, ``"OK"``, a one-line JSON ack) collide
        constantly, so an unobserved tool's output would be vouched for
        by an identical output from an observed one. Measured on a real
        152-result conversation, unscoped matching reported 76
        provenanced items against 49 records — 27 of them belonging to
        tools the ledger had never seen.

        Records whose own ``tool`` is ``None`` still match: the recorder
        stores that for executions the enforcement site could not name,
        and excluding them would manufacture findings against outputs
        that were genuinely observed.

        :param digest: Lowercase hex digest to look for.
        :param tool: Tool the output came from, when known.
        :returns: The matching record, or ``None``.
        """
        for record in reversed(self.records):
            if record.digest != digest:
                continue
            if tool is None or record.tool is None or record.tool == tool:
                return record
        return None


def read_ledger(session_state: object) -> LedgerView:
    """
    Parse the ledger out of a conversation's ``session_state``.

    Tolerant by design: this reads a shared key/value store that other
    policies also write, so anything unexpected is counted and reported
    rather than raised.

    :param session_state: The conversation's session state — a mapping,
        or anything else (treated as an empty, unattested ledger).
    :returns: The parsed :class:`LedgerView`.
    """
    if not isinstance(session_state, dict):
        return LedgerView(attestation=None, records=(), malformed=0, count=None, pruned=0)

    raw_attestation = session_state.get(ATTESTATION_KEY)
    attestation = raw_attestation if isinstance(raw_attestation, dict) else None

    raw_records = session_state.get(RECORDS_KEY)
    parsed: list[ToolResultRecord] = []
    malformed = 0
    if isinstance(raw_records, list):
        for entry in raw_records:
            record = ToolResultRecord.from_state_value(entry)
            if record is None:
                malformed += 1
            else:
                parsed.append(record)
    elif raw_records is not None:
        # The key exists but is not a list — the store was written by
        # something else under our name. Report it as one malformed entry.
        malformed = 1

    raw_count = session_state.get(COUNT_KEY)
    count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else None

    pruned = _counter(session_state.get(PRUNED_KEY))
    errors = _counter(session_state.get(ERRORS_KEY))

    return LedgerView(
        attestation=attestation,
        records=tuple(parsed),
        malformed=malformed,
        count=count,
        pruned=pruned,
        errors=errors,
    )


def _counter(value: object) -> int:
    """
    Narrow a stored counter to a non-negative ``int``.

    ``bool`` is excluded on purpose: it is an ``int`` in Python, and a
    ``True`` written under one of our keys is corruption, not a count.

    :param value: The stored value.
    :returns: The count, or ``0`` when absent or not a plain integer.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def state_updates_for_record(
    record: ToolResultRecord,
    session_state: object,
    *,
    recorder: str,
    max_records: int = DEFAULT_MAX_RECORDS,
    now: int | None = None,
) -> list[StateUpdateEntry]:
    """
    Build the state updates that commit *record* to the ledger.

    The engine applies these in list order, so the attestation is written
    before the first record and the counter is bumped last.

    :param record: The observation to store.
    :param session_state: Session state as delivered on the event; used
        only to decide whether the attestation exists and whether the cap
        has been reached.
    :param recorder: Dotted path of the recording policy, stamped into a
        freshly opened attestation.
    :param max_records: Cap on stored records; must be at least 1.
    :param now: Override for the attestation timestamp (tests).
    :returns: Ordered state updates, e.g. ``[{"key": …, "action":
        "append", "value": {...}}, {"key": …, "action": "increment",
        "value": 1}]``.
    :raises ValueError: If *max_records* is below 1 — a zero cap would
        record nothing while reporting success.
    """
    if max_records < 1:
        raise ValueError(f"max_records must be >= 1, got {max_records}")

    state = session_state if isinstance(session_state, dict) else {}
    updates: list[StateUpdateEntry] = []

    if not isinstance(state.get(ATTESTATION_KEY), dict):
        updates.append(
            {
                "key": ATTESTATION_KEY,
                "action": "set",
                "value": open_attestation(recorder=recorder, max_records=max_records, now=now),
            },
        )

    existing = state.get(RECORDS_KEY)
    stored = existing if isinstance(existing, list) else []
    value = record.to_state_value()

    if len(stored) >= max_records:
        # At the cap: rewrite the list as its tail plus the new record.
        # ``set`` (not ``append``) is required to drop the head, and the
        # number dropped is added to the pruned counter so a later miss
        # reads as undecidable rather than as a forgery.
        keep_count = max_records - 1
        tail = stored[len(stored) - keep_count :] if keep_count > 0 else []
        dropped = len(stored) - len(tail)
        updates.append({"key": RECORDS_KEY, "action": "set", "value": [*tail, value]})
        if dropped > 0:
            updates.append({"key": PRUNED_KEY, "action": "increment", "value": dropped})
    else:
        updates.append({"key": RECORDS_KEY, "action": "append", "value": value})

    updates.append({"key": COUNT_KEY, "action": "increment", "value": 1})
    return updates
