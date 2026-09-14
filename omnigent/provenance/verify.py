"""Verification: does the ledger vouch for this tool result?

The question a reviewer actually has is narrow — *"was this output, the
one sitting in the transcript, ever observed leaving a tool?"* — and the
answer has to admit three shapes, not two:

- **yes**, a record carries its digest;
- **no**, the ledger is attested and complete and holds nothing like it;
- **cannot tell**, because the recorder never ran here, or the ledger
  disagrees with its own counter, or the record aged out of the cap.

Collapsing the third shape into either of the first two is the failure
this module exists to avoid. A verifier that answers "clean" when no
recorder was ever wired is worse than no verifier: it converts a missing
control into a passing gate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum

from omnigent.provenance.ledger import LedgerView
from omnigent.provenance.records import ToolResultRecord, canonical_text, digest_text


class Verdict(str, Enum):
    """
    Outcome of verifying one tool result against the ledger.

    :cvar PROVENANCED: A record carries this output's digest — the
        platform observed this exact output leaving a tool.
    :cvar UNPROVENANCED: The ledger is attested and internally
        consistent and holds no record of this output. This is the
        finding: the result is indistinguishable from text authored
        inside the conversation.
    :cvar UNDECIDABLE_NO_LEDGER: No attestation for this conversation —
        the recorder was never wired, so nothing can be concluded.
    :cvar UNDECIDABLE_LEDGER_INCONSISTENT: The record counter disagrees
        with the stored entries; records were lost or corrupted.
    :cvar UNDECIDABLE_PRUNED: No match, but the cap dropped records from
        this conversation, so the absence proves nothing.
    :cvar UNDECIDABLE_RECORDER_ERRORS: No match, but the recorder failed
        on some evaluations in this conversation, so some real outputs
        were never recorded and the absence proves nothing.
    :cvar UNDECIDABLE_TOOL_UNCOVERED: No match, and the ledger holds no
        record for this tool at all — or the tool could not be
        determined. The ``TOOL_RESULT`` phase does not run on every
        dispatch path, so a whole tool being absent reads as "this path
        is not observed here", not as "this output was invented".
    """

    PROVENANCED = "PROVENANCED"
    UNPROVENANCED = "UNPROVENANCED"
    UNDECIDABLE_NO_LEDGER = "UNDECIDABLE_NO_LEDGER"
    UNDECIDABLE_LEDGER_INCONSISTENT = "UNDECIDABLE_LEDGER_INCONSISTENT"
    UNDECIDABLE_PRUNED = "UNDECIDABLE_PRUNED"
    UNDECIDABLE_RECORDER_ERRORS = "UNDECIDABLE_RECORDER_ERRORS"
    UNDECIDABLE_TOOL_UNCOVERED = "UNDECIDABLE_TOOL_UNCOVERED"


# Worst-first ordering used to summarize a whole transcript. An
# unprovenanced result outranks every undecidable state because it is the
# only verdict that names a concrete defect; among the undecidables, an
# inconsistent ledger outranks a missing one because it means a control
# that was wired stopped holding.
_SEVERITY: dict[Verdict, int] = {
    Verdict.PROVENANCED: 0,
    Verdict.UNDECIDABLE_PRUNED: 1,
    Verdict.UNDECIDABLE_TOOL_UNCOVERED: 2,
    Verdict.UNDECIDABLE_RECORDER_ERRORS: 3,
    Verdict.UNDECIDABLE_NO_LEDGER: 4,
    Verdict.UNDECIDABLE_LEDGER_INCONSISTENT: 5,
    Verdict.UNPROVENANCED: 6,
}


@dataclass(frozen=True)
class TranscriptItem:
    """
    One ``function_call_output`` item as the conversation store holds it.

    :param item_id: The item id, e.g. ``"fco_9a1b…"``. Used only to name
        the finding.
    :param call_id: The tool call this output answers, e.g.
        ``"call_abc123"``.
    :param output: The tool's stored output string.
    :param position: Zero-based ordering index within the conversation.
    :param tool: Name of the tool that produced it, joined from the
        paired ``function_call`` item, e.g. ``"sys_os_shell"``. ``None``
        when the pairing could not be made — which is itself a reason
        not to call a miss a fabrication.
    """

    item_id: str
    call_id: str
    output: str
    position: int = -1
    tool: str | None = None


@dataclass(frozen=True)
class ItemVerdict:
    """
    The verdict for one transcript item.

    :param item: The item that was checked.
    :param verdict: The outcome.
    :param digest: Digest computed for the item under the ``text`` rule.
    :param matched: The record that vouched for it, when one did.
    :param detail: One-line human-readable explanation.
    """

    item: TranscriptItem
    verdict: Verdict
    digest: str
    matched: ToolResultRecord | None
    detail: str

    @property
    def ok(self) -> bool:
        """Whether this item verified as provenanced."""
        return self.verdict is Verdict.PROVENANCED


@dataclass(frozen=True)
class VerificationReport:
    """
    The result of verifying a whole transcript against one ledger.

    :param items: Per-item verdicts in transcript order.
    :param ledger: The ledger the items were checked against.
    """

    items: tuple[ItemVerdict, ...]
    ledger: LedgerView

    @property
    def counts(self) -> dict[Verdict, int]:
        """Number of items per verdict, verdicts with zero omitted."""
        tally: dict[Verdict, int] = {}
        for entry in self.items:
            tally[entry.verdict] = tally.get(entry.verdict, 0) + 1
        return tally

    @property
    def worst_verdict(self) -> Verdict | None:
        """
        The most severe verdict present, or ``None`` for no items.

        ``None`` is deliberately not "clean": a transcript with nothing
        to verify has proven nothing, and callers must say so rather than
        reporting success.
        """
        if not self.items:
            return None
        return max((entry.verdict for entry in self.items), key=lambda v: _SEVERITY[v])

    @property
    def unprovenanced(self) -> tuple[ItemVerdict, ...]:
        """Only the items that are demonstrably unvouched-for."""
        return tuple(entry for entry in self.items if entry.verdict is Verdict.UNPROVENANCED)

    @property
    def all_provenanced(self) -> bool:
        """
        Whether every item verified as provenanced.

        ``False`` for an empty transcript — nothing was verified.
        """
        return bool(self.items) and all(entry.ok for entry in self.items)


def candidate_digests(output: str) -> tuple[str, ...]:
    """
    Digests the stored *output* could legitimately have been recorded as.

    The recorder hashes the payload the policy layer handed it. For a
    locally dispatched tool that payload is the same string the store
    keeps, so the ``text`` rule matches. For a result that arrived as a
    parsed object, the store keeps its serialized form while the record
    holds the canonical-JSON digest, and the two texts differ by key
    order and whitespace — so the JSON re-canonicalization is offered as
    a second candidate.

    :param output: The stored output string, e.g. ``'{"b": 1, "a": 2}'``.
    :returns: Candidate digests, most likely first.
    """
    candidates = [digest_text(output)]
    stripped = output.strip()
    if stripped[:1] in ("{", "["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return tuple(candidates)
        text, _kind = canonical_text(parsed)
        digest = digest_text(text)
        if digest not in candidates:
            candidates.append(digest)
    return tuple(candidates)


def verify_item(item: TranscriptItem, ledger: LedgerView) -> ItemVerdict:
    """
    Verify one transcript item against *ledger*.

    :param item: The stored tool output to check.
    :param ledger: The conversation's parsed ledger.
    :returns: The item's verdict.
    """
    digests = candidate_digests(item.output)
    primary = digests[0]

    if not ledger.attested:
        return ItemVerdict(
            item=item,
            verdict=Verdict.UNDECIDABLE_NO_LEDGER,
            digest=primary,
            matched=None,
            detail=(
                "no provenance ledger for this conversation — the recorder policy "
                "was never attached, so nothing can be concluded about this output"
            ),
        )

    if not ledger.consistent:
        return ItemVerdict(
            item=item,
            verdict=Verdict.UNDECIDABLE_LEDGER_INCONSISTENT,
            digest=primary,
            matched=None,
            detail=(
                f"ledger counter says {ledger.count} records but "
                f"{len(ledger.records)} parsed, {ledger.malformed} malformed, "
                f"{ledger.pruned} pruned — records were lost or corrupted"
            ),
        )

    for digest in digests:
        matched = ledger.find(digest, item.tool)
        if matched is not None:
            return ItemVerdict(
                item=item,
                verdict=Verdict.PROVENANCED,
                digest=primary,
                matched=matched,
                detail=(
                    f"observed at {matched.observed_at} from "
                    f"{matched.tool or 'an unnamed tool'} ({matched.payload_kind} payload)"
                ),
            )

    if ledger.errors > 0:
        # The recorder itself failed on some evaluations, so real outputs
        # went unrecorded for a reason that is nobody's fabrication.
        # Reported ahead of pruning because a broken recorder is a
        # different thing to go fix than a full cap.
        return ItemVerdict(
            item=item,
            verdict=Verdict.UNDECIDABLE_RECORDER_ERRORS,
            digest=primary,
            matched=None,
            detail=(
                f"no record carries this digest, but the recorder failed on "
                f"{ledger.errors} evaluation(s) in this conversation, so its "
                "absence proves nothing"
            ),
        )

    if ledger.pruned > 0:
        return ItemVerdict(
            item=item,
            verdict=Verdict.UNDECIDABLE_PRUNED,
            digest=primary,
            matched=None,
            detail=(
                f"no record carries this digest, but {ledger.pruned} record(s) aged "
                "out of the cap, so its absence proves nothing"
            ),
        )

    if item.tool is None or not ledger.covers_tool(item.tool):
        # The TOOL_RESULT phase does not run on every dispatch path —
        # a locally dispatched builtin on an in-process harness reaches
        # no evaluation at all. If the ledger has never recorded a
        # single result for this tool, the likeliest reading is that
        # the path is unobserved here, not that the output was made up.
        # Calling that UNPROVENANCED would turn a coverage gap into an
        # accusation.
        which = f"tool {item.tool!r}" if item.tool else "this output's tool"
        why = (
            "could not be determined from the transcript"
            if item.tool is None
            else "has no record in this conversation's ledger, so its dispatch path "
            "is probably not observed here"
        )
        return ItemVerdict(
            item=item,
            verdict=Verdict.UNDECIDABLE_TOOL_UNCOVERED,
            digest=primary,
            matched=None,
            detail=f"no record carries this digest, and {which} {why}",
        )

    return ItemVerdict(
        item=item,
        verdict=Verdict.UNPROVENANCED,
        digest=primary,
        matched=None,
        detail=(
            f"the ledger is complete, it holds records for {item.tool!r}, and none of "
            "them carries this digest — this output is indistinguishable from text "
            "authored inside the conversation"
        ),
    )


def verify_transcript(
    items: tuple[TranscriptItem, ...] | list[TranscriptItem],
    ledger: LedgerView,
) -> VerificationReport:
    """
    Verify every tool output in a transcript against one ledger.

    :param items: The conversation's ``function_call_output`` items.
    :param ledger: The conversation's parsed ledger.
    :returns: The full report.
    """
    return VerificationReport(
        items=tuple(verify_item(item, ledger) for item in items),
        ledger=ledger,
    )
