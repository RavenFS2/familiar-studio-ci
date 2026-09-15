"""
Durable failure corpus — mining, deduplication, and an append-only log.

Why this package exists
-----------------------

The platform has a typed failure taxonomy already
(:mod:`omnigent.runtime.failure_classification`), and it is good. It is
also blind on the only failure record that survives a restart. Its
signals — a ``ToolCallStatus``, a ``PolicyAction``, a live exception, an
``ExecutorError.retryable`` flag — exist inside a dispatch turn and are
gone by the time anything is persisted. What lands in storage is
``{source, code, message}``.

Measured on this platform's own live conversation stores:
``classify_failure`` returns ``UNKNOWN`` for **59 of 59** persisted error
items, because the durable record carries no signal it knows how to read.
The taxonomy was not merely unwired; on stored data it was unusable.

So the corpus needs three things the classifier cannot supply on its own:

1. **Normalization before identity.** The most frequent real failure here
   is a provider session limit whose message embeds the reset clock.
   Deduplicating raw text turns one standing quota wall into two dozen
   unrelated one-offs. :mod:`omnigent.failure_ledger.normalization`
   replaces a narrow, grounded set of volatile spans before fingerprinting
   — and deliberately leaves meaningful numbers such as JSON-RPC ``-32600``
   alone.
2. **A grounded pattern layer.** :mod:`omnigent.failure_ledger.patterns`
   supplies the surface a failure came from and whether retrying now,
   after a reset, or never is correct — the dimension the original retry
   incident actually needed. It records its read *beside* the classifier's
   verdict and never overwrites it, so the gap between what the runtime
   knows and what storage keeps stays visible.
3. **Counts that cannot drift.** :mod:`omnigent.failure_ledger.ledger`
   appends occurrences and nothing else; every count, window and
   confidence tier is derived on read by
   :mod:`omnigent.failure_ledger.mining`. Re-mining an overlapping window
   appends nothing, so a second run cannot promote half the ledger to a
   higher confidence tier on no new evidence.

Nothing here mutates a live store: sources open SQLite with ``mode=ro``,
and the log lives wherever the caller points it — the CLI refuses to
default that path.

Entry point: ``python -m omnigent.failure_ledger`` (mine / report / rules).

The invariant set — mine structured failures, fingerprint and dedupe into
a logbook, score confidence by recurrence, prune for reporting — was
surfaced by benchmarking ``superqode.harness.self_improve`` at
``v0.2.115`` (Apache-2.0) and reimplemented independently against this
repository's own types and its own observed failure data. No SuperQode
source was copied.
"""

from __future__ import annotations

from omnigent.failure_ledger.evaluation import (
    DEFAULT_MIN_HELD_OUT_SECONDS,
    FAIL,
    INSUFFICIENT,
    PASS,
    ClassRate,
    EvaluationResult,
    evaluate_candidate,
    split_at,
    to_evidence_ref,
)
from omnigent.failure_ledger.ledger import (
    DEFAULT_LEDGER_RELATIVE_PATH,
    LEDGER_SCHEMA_VERSION,
    AppendResult,
    ReadResult,
    append_observations,
    observation_id,
    read_observations,
    sample_messages,
)
from omnigent.failure_ledger.mining import (
    CONFIDENCE_EMERGING,
    CONFIDENCE_ESTABLISHED,
    CONFIDENCE_SINGLE,
    LedgerDigest,
    LedgerEntry,
    Observation,
    RawFailure,
    confidence_for,
    digest,
    fold,
    observe,
    prune,
)
from omnigent.failure_ledger.normalization import (
    failure_fingerprint,
    normalization_rules,
    normalize_message,
)
from omnigent.failure_ledger.patterns import (
    RETRY_AFTER_RESET,
    RETRY_NEVER,
    RETRY_NOW,
    RETRY_UNKNOWN,
    UNMATCHED,
    FailurePattern,
    PatternMatch,
    match_pattern,
    pattern_inventory,
)
from omnigent.failure_ledger.sources import read_conversation_errors, read_junit_failures

__all__ = [
    "CONFIDENCE_EMERGING",
    "CONFIDENCE_ESTABLISHED",
    "CONFIDENCE_SINGLE",
    "DEFAULT_LEDGER_RELATIVE_PATH",
    "DEFAULT_MIN_HELD_OUT_SECONDS",
    "FAIL",
    "INSUFFICIENT",
    "LEDGER_SCHEMA_VERSION",
    "PASS",
    "RETRY_AFTER_RESET",
    "RETRY_NEVER",
    "RETRY_NOW",
    "RETRY_UNKNOWN",
    "UNMATCHED",
    "AppendResult",
    "ClassRate",
    "EvaluationResult",
    "FailurePattern",
    "LedgerDigest",
    "LedgerEntry",
    "Observation",
    "PatternMatch",
    "RawFailure",
    "ReadResult",
    "append_observations",
    "confidence_for",
    "digest",
    "evaluate_candidate",
    "failure_fingerprint",
    "fold",
    "match_pattern",
    "normalization_rules",
    "normalize_message",
    "observation_id",
    "observe",
    "pattern_inventory",
    "prune",
    "read_conversation_errors",
    "read_junit_failures",
    "read_observations",
    "sample_messages",
    "split_at",
    "to_evidence_ref",
]
