"""Tool-result provenance — an execution record the agent cannot author.

The hole this package fills
---------------------------

A tool result that reaches the model — and later a reviewer — is just
text. Nothing in the platform separates *"this string came out of an
execution the platform observed"* from *"this string was authored inside
the conversation"*. That was established by running, not by reading: the
``tool_result`` event the policy layer hands a callable carries exactly
``type``, ``target``, ``data``, ``context``, ``session_state``,
``llm_client`` and ``request_data``, and its ``context`` carries
``actor``, ``harness``, ``labels``, ``model``, ``subtree_usage``,
``usage`` and ``user_daily_cost``. No field of origin appears anywhere
in either, so a reviewer holding a transcript has nothing to check.

Neighbouring machinery does *not* close it. ``FilesystemRegistry``
(:mod:`omnigent.runtime.filesystem_registry`) is per-session, in-memory,
evicted on teardown, records only *path + operation*, and its git-backed
implementation reports working-tree changes "regardless of which process
wrote them" — i.e. it attributes nothing. The conversation store holds
the transcript itself in ``conversation_items``, and the transcript is
precisely the surface that cannot be told apart from an invented one.

The shape of the answer
-----------------------

The record is written by platform code at a point the model cannot write
to, and it is *not* stored inside the transcript:

- the recorder is a built-in ``TOOL_RESULT`` policy
  (:mod:`omnigent.policies.builtins.tool_provenance`);
- its records land in the conversation's persisted ``session_state``
  through the engine's own ``append`` / ``increment`` state updates, so
  the append-only property is enforced by the engine rather than by
  convention;
- verification (:mod:`omnigent.provenance.verify`) recomputes the digest
  of a tool result as it appears in the transcript and asks the ledger
  whether such an execution was observed.

Only the *digest* of the output is recorded, never a prefix of it. The
transcript already holds the text; duplicating even the first line of a
tool result into a second store would copy secrets for no verification
gain. (The donor design this was taken from — the git-notes command log
in ``dagger/container-use`` — stores the full output, which is right for
its threat model and wrong for ours.)

Absence is never silence
------------------------

The one failure mode that would make this worthless is a verifier that
answers "clean" when the recorder never ran. So the ledger opens with an
explicit attestation record, and a conversation without one verifies as
:data:`~omnigent.provenance.verify.Verdict.UNDECIDABLE_NO_LEDGER` — not
as provenanced. Pruning, likewise, is counted and reported rather than
silently dropping the old tail.
"""

from __future__ import annotations

from omnigent.provenance.ledger import (
    ATTESTATION_KEY,
    COUNT_KEY,
    ERRORS_KEY,
    PRUNED_KEY,
    RECORDS_KEY,
    LedgerView,
    open_attestation,
    read_ledger,
    state_updates_for_record,
)
from omnigent.provenance.records import (
    DIGEST_ALGORITHM,
    RECORD_VERSION,
    PayloadKind,
    ToolResultRecord,
    canonical_text,
    digest_payload,
)
from omnigent.provenance.verify import (
    ItemVerdict,
    TranscriptItem,
    Verdict,
    VerificationReport,
    verify_transcript,
)

__all__ = [
    "ATTESTATION_KEY",
    "COUNT_KEY",
    "DIGEST_ALGORITHM",
    "ERRORS_KEY",
    "PRUNED_KEY",
    "RECORDS_KEY",
    "RECORD_VERSION",
    "ItemVerdict",
    "LedgerView",
    "PayloadKind",
    "ToolResultRecord",
    "TranscriptItem",
    "Verdict",
    "VerificationReport",
    "canonical_text",
    "digest_payload",
    "open_attestation",
    "read_ledger",
    "state_updates_for_record",
    "verify_transcript",
]
