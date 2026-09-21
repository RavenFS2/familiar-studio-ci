"""A review verdict binds one exact SHA, and keeps binding it after storage.

A run had to be cancelled because an agent was about to run cleanup AFTER
sending its version to review. The reviewer would have approved a tree
that no longer existed — and the approval would have been indistinguishable
from an approval of the tree that did.

:mod:`omnigent.orchestration.artifact_bound_delivery_gate` already refuses
that at evaluation time (``CANDIDATE_DIGEST_MISMATCH``,
``REVIEW_CANDIDATE_MISMATCH``, ``REVIEWER_MUTATED_TREE``, ``TARGET_DRIFT``),
and the delivery queue refuses a review packet whose digest disagrees. Both
checks happen once, while the decision is being made. Afterwards the
decision is a row: a receipt that says ``READY_FOR_HUMAN_MERGE`` keeps
saying it however far the tree has moved since, because nothing asks again.

This module is the second half of the same rule — the ask-again half. It is
pure and structural: give it a stored receipt and what the artifacts look
like NOW, and it says whether the frozen verdict still describes them.

Two deliberate refusals:

- nothing is ever mutated. A receipt is an append-only record of a decision
  that WAS taken; staleness is computed at read time and reported next to
  it, so the history stays truthful and the readout stops being wrong;
- an unobserved current state is never silently treated as a match. Not
  knowing and knowing-it-is-unchanged are different answers, and the second
  one is the one that lets a superseded approval through.
"""

from __future__ import annotations

import re
from typing import Protocol

#: The candidate the reviewer read is not the candidate on disk now. The
#: verdict does not carry over: a new review is required for the new SHA.
SUPERSEDED_BY_MUTATION = "SUPERSEDED_BY_MUTATION"
#: The merge target moved after the review, so the reviewed change would
#: land somewhere the reviewer never saw.
TARGET_MOVED_SINCE_REVIEW = "TARGET_MOVED_SINCE_REVIEW"
#: No current digest was supplied for one side, so freshness could not be
#: established there. Reported rather than assumed in either direction.
CURRENT_STATE_UNOBSERVED = "CURRENT_STATE_UNOBSERVED"
#: A digest that is not 64 lowercase hex characters cannot confirm equality
#: with anything, so the receipt fails closed instead of reading as fresh.
MALFORMED_CURRENT_DIGEST = "MALFORMED_CURRENT_DIGEST"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class FrozenReviewReceipt(Protocol):
    """The read-time shape of a stored receipt this module needs.

    Structural on purpose: a persisted
    :class:`omnigent.entities.DeliveryReceipt` satisfies it without this
    kernel importing the storage layer.

    :param reviewed_candidate_digest: The exact candidate digest the
        reviewer evaluated — the SHA the verdict froze.
    :param reviewed_target_digest: The exact target digest the reviewer
        expected the change to land on.
    """

    @property
    def reviewed_candidate_digest(self) -> str:  # pragma: no cover - protocol
        ...

    @property
    def reviewed_target_digest(self) -> str:  # pragma: no cover - protocol
        ...


def _is_sha256(value: object) -> bool:
    """Return whether a value is a usable 64-hex digest."""
    return isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None


def is_receipt_stale(
    receipt: FrozenReviewReceipt,
    current_candidate_digest: str | None,
    current_target_digest: str | None,
) -> tuple[bool, tuple[str, ...]]:
    """Ask whether a stored verdict still describes the current artifacts.

    Pure comparison of digests; reads nothing and writes nothing.

    :param receipt: The stored receipt, carrying the digests the review
        froze.
    :param current_candidate_digest: The candidate artifact-set digest as
        it is now, or ``None`` when the caller did not observe it.
    :param current_target_digest: The merge target's digest as it is now,
        or ``None`` when the caller did not observe it.
    :returns: ``(stale, reason_codes)``. ``stale`` is ``True`` whenever a
        side that COULD be compared disagreed, or whenever a digest on
        either side was unreadable — an unusable comparison is a failed
        comparison, never a passed one. ``reason_codes`` may be non-empty
        with ``stale`` ``False``: that is the
        :data:`CURRENT_STATE_UNOBSERVED` case, where nothing disagreed
        because nothing was checked.
    """
    codes: list[str] = []
    stale = False
    malformed = False
    unobserved = False

    for current, frozen, drift_code in (
        (current_candidate_digest, receipt.reviewed_candidate_digest, SUPERSEDED_BY_MUTATION),
        (current_target_digest, receipt.reviewed_target_digest, TARGET_MOVED_SINCE_REVIEW),
    ):
        if current is None:
            unobserved = True
            continue
        if not _is_sha256(current) or not _is_sha256(frozen):
            malformed = True
            stale = True
            continue
        if current != frozen:
            codes.append(drift_code)
            stale = True
    if malformed:
        codes.append(MALFORMED_CURRENT_DIGEST)
    if unobserved:
        codes.append(CURRENT_STATE_UNOBSERVED)
    return stale, tuple(codes)
