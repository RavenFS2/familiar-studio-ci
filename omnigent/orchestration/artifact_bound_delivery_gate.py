"""
FS-OMNI-10 ``ArtifactBoundDeliveryGate`` — pure, deterministic,
fail-closed readiness evaluator.

``evaluate_delivery`` answers exactly one question: given a candidate
artifact set, a bound review, and the current target state, is this
change :data:`READY_FOR_HUMAN_MERGE`? It performs no I/O — no
filesystem access, no subprocess, no persistence, no network — and
every input/output type is an immutable ``frozen`` dataclass. Calling
it twice with equal inputs always returns an equal
:class:`DeliveryGateDecision`.

This is a report, not an actuator: :data:`READY_FOR_HUMAN_MERGE` means
a human may now merge, not that anything has merged, and there is no
merge/Git/persistence path anywhere in this module. See
``lanes/handoffs/FS-OMNI-10.md`` in the coordination workspace for the
non-goals this slice explicitly excludes (DB/store, API/UI/OpenAPI,
runner wiring, Git operations, TeamBlueprint/DAG/leases/quota,
subprocess target snapshot, install/release/``LIVE-RUN``).

Design borrows the delivery-gate invariants surfaced by the SuperQode
source audit (``docs/research/2026-08-24-superqode-source-audit.md``,
§6.1/§12.1: candidate digest + target-drift gate, evidence-only
reviewer postcondition, structured verdict) and the approved universal
orchestration design's "review is bound to an immutable artifact or
revision" / "no reviewer sees ... primary conclusion" invariants
(``kimi-sessions/stability-dogfood/docs/superpowers/specs/
2026-08-03-universal-multimodel-team-orchestration-design.md``), but
reimplements them independently against this repository's own types.
No SuperQode source was copied.

Reason codes and their canonical priority order
-------------------------------------------------

:func:`evaluate_delivery` never raises for a well-typed call: every
failure is reported as one or more of the following reason codes, in
this fixed order (the order a multi-error decision's ``reason_codes``
is always sorted into, regardless of which order the underlying
violations were discovered in):

1. ``MALFORMED_INPUT`` — the call itself could not be evaluated (wrong
   argument shapes/types); no other code is meaningful alongside it,
   so it is reported alone.
2. ``EMPTY_ARTIFACT_SET``
3. ``DUPLICATE_ARTIFACT_PATH``
4. ``MALFORMED_ARTIFACT_PATH``
5. ``MALFORMED_ARTIFACT_SHA256``
6. ``NEGATIVE_ARTIFACT_SIZE``
7. ``CANDIDATE_DIGEST_MISMATCH``
8. ``CANDIDATE_AUTHOR_IDENTITY_MISSING``
9. ``SELF_CHECK_EVIDENCE_MISSING``
10. ``SELF_CHECK_FAILED``
11. ``REVIEWER_IDENTITY_MISSING``
12. ``REVIEWER_PROVIDER_MISSING``
13. ``SAME_AUTHOR_REVIEWER``
14. ``REVIEW_EVIDENCE_MISSING``
15. ``REVIEW_CANDIDATE_MISMATCH``
16. ``REVIEWER_MUTATED_TREE``
17. ``REVIEW_NOT_APPROVED``
18. ``TARGET_DRIFT``
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

READY_FOR_HUMAN_MERGE = "READY_FOR_HUMAN_MERGE"
NOT_READY = "NOT_READY"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_INPUT = "MALFORMED_INPUT"
EMPTY_ARTIFACT_SET = "EMPTY_ARTIFACT_SET"
DUPLICATE_ARTIFACT_PATH = "DUPLICATE_ARTIFACT_PATH"
MALFORMED_ARTIFACT_PATH = "MALFORMED_ARTIFACT_PATH"
MALFORMED_ARTIFACT_SHA256 = "MALFORMED_ARTIFACT_SHA256"
NEGATIVE_ARTIFACT_SIZE = "NEGATIVE_ARTIFACT_SIZE"
CANDIDATE_DIGEST_MISMATCH = "CANDIDATE_DIGEST_MISMATCH"
CANDIDATE_AUTHOR_IDENTITY_MISSING = "CANDIDATE_AUTHOR_IDENTITY_MISSING"
SELF_CHECK_EVIDENCE_MISSING = "SELF_CHECK_EVIDENCE_MISSING"
SELF_CHECK_FAILED = "SELF_CHECK_FAILED"
REVIEWER_IDENTITY_MISSING = "REVIEWER_IDENTITY_MISSING"
REVIEWER_PROVIDER_MISSING = "REVIEWER_PROVIDER_MISSING"
SAME_AUTHOR_REVIEWER = "SAME_AUTHOR_REVIEWER"
REVIEW_EVIDENCE_MISSING = "REVIEW_EVIDENCE_MISSING"
REVIEW_CANDIDATE_MISMATCH = "REVIEW_CANDIDATE_MISMATCH"
REVIEWER_MUTATED_TREE = "REVIEWER_MUTATED_TREE"
REVIEW_NOT_APPROVED = "REVIEW_NOT_APPROVED"
TARGET_DRIFT = "TARGET_DRIFT"

# Canonical priority order for `DeliveryGateDecision.reason_codes`. The
# set of codes discovered during one evaluation is filtered through this
# tuple, so the returned order never depends on artifact list order,
# dict/set iteration order, or which check happened to run first.
_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_INPUT,
    EMPTY_ARTIFACT_SET,
    DUPLICATE_ARTIFACT_PATH,
    MALFORMED_ARTIFACT_PATH,
    MALFORMED_ARTIFACT_SHA256,
    NEGATIVE_ARTIFACT_SIZE,
    CANDIDATE_DIGEST_MISMATCH,
    CANDIDATE_AUTHOR_IDENTITY_MISSING,
    SELF_CHECK_EVIDENCE_MISSING,
    SELF_CHECK_FAILED,
    REVIEWER_IDENTITY_MISSING,
    REVIEWER_PROVIDER_MISSING,
    SAME_AUTHOR_REVIEWER,
    REVIEW_EVIDENCE_MISSING,
    REVIEW_CANDIDATE_MISMATCH,
    REVIEWER_MUTATED_TREE,
    REVIEW_NOT_APPROVED,
    TARGET_DRIFT,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

# Domain separator for the aggregate artifact-set digest. Bumping the
# version suffix is a deliberate breaking change to the digest scheme.
_ARTIFACT_SET_DIGEST_DOMAIN = (
    b"omnigent.orchestration.artifact_bound_delivery_gate.artifact_set.v1"
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """
    One canonical artifact identity inside a candidate's artifact set.

    :param path: Canonical, repo-relative artifact path. Must be
        nonempty, must not be absolute, must not use ``\\`` or ``..``
        segments, and must not have leading/trailing whitespace or a
        trailing ``/``.
    :param sha256: The artifact's declared content digest as 64
        lowercase hex characters.
    :param size_bytes: The artifact's declared size. Must be
        nonnegative.
    """

    path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """
    A pointer to evidence backing a self-check or a review.

    This type carries no content, only a reference to where the
    evidence lives (e.g. a CI run id, a log path, a receipt id) plus
    whether that check succeeded. It is deliberately opaque: this
    module never reads through the reference, it only checks that one
    was recorded.

    :param kind: Short evidence category, e.g. ``"self_check"`` or
        ``"review"``. Must be nonempty for the evidence to count as
        present.
    :param reference: Identifier/pointer to the evidence artifact.
        Must be nonempty for the evidence to count as present.
    :param succeeded: Whether the referenced check succeeded. Only
        enforced for :attr:`CandidateReceipt.self_check_evidence`;
        review evidence only needs to be present (the review's
        :attr:`ReviewReceipt.verdict` carries the review outcome).
    """

    kind: str
    reference: str
    succeeded: bool


@dataclass(frozen=True, slots=True)
class CandidateReceipt:
    """
    The immutable candidate under review: an artifact set plus its
    declared aggregate digest, author identity, and self-check
    evidence.

    :param artifacts: The candidate's artifact set. Normalized to a
        tuple in ``__post_init__`` so the receipt stays immutable even
        when constructed from a list.
    :param candidate_digest: The declared aggregate digest of
        ``artifacts``, as produced by
        :func:`compute_artifact_set_digest`. :func:`evaluate_delivery`
        recomputes this digest from ``artifacts`` and rejects the
        candidate if they disagree.
    :param author_identity: Durable identity of the artifact set's
        producer. Compared against
        :attr:`ReviewReceipt.reviewer_identity` to reject a
        same-author "review".
    :param self_check_evidence: Evidence that the producer's own
        self-check ran and passed before requesting review.
    """

    artifacts: tuple[ArtifactRef, ...]
    candidate_digest: str
    author_identity: str
    self_check_evidence: EvidenceRef

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifacts", tuple(self.artifacts))


@dataclass(frozen=True, slots=True)
class ReviewReceipt:
    """
    An independent reviewer's immutable verdict, bound to an exact
    candidate digest and an exact expected target.

    :param reviewed_candidate_digest: The exact
        :attr:`CandidateReceipt.candidate_digest` the reviewer
        evaluated. A later candidate revision with a different digest
        makes this review stale.
    :param reviewed_target_digest: The exact target digest the
        reviewer expected the change to land on. Compared against
        :attr:`TargetSnapshot.current_target_digest` to reject a
        review whose target has since moved.
    :param verdict: The reviewer's structured verdict. Only the exact
        string ``"APPROVE"`` counts as approval; every other value
        (including near-misses like ``"approved"`` or ``"APPROVED"``)
        fails closed.
    :param reviewer_identity: Durable identity of the reviewer. Must
        be nonempty and must differ from
        :attr:`CandidateReceipt.author_identity`.
    :param reviewer_provider: The reviewer's model/vendor family (e.g.
        ``"anthropic"``, ``"openai"``). Must be nonempty.
    :param review_evidence: Evidence that the review actually ran
        (e.g. a review-report reference).
    :param pre_tree_digest: Digest of the workspace tree immediately
        before the reviewer's read-only pass.
    :param post_tree_digest: Digest of the workspace tree immediately
        after the reviewer's read-only pass. Reviewers are evidence-only:
        this must equal ``pre_tree_digest``, or the review is rejected
        as a mutation.
    """

    reviewed_candidate_digest: str
    reviewed_target_digest: str
    verdict: str
    reviewer_identity: str
    reviewer_provider: str
    review_evidence: EvidenceRef
    pre_tree_digest: str
    post_tree_digest: str


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    """
    The current state of the merge target, as of evaluation time.

    :param current_target_digest: The target's current digest. Must
        exactly match :attr:`ReviewReceipt.reviewed_target_digest`, or
        the target has drifted since the review and the candidate is
        rejected.
    """

    current_target_digest: str


@dataclass(frozen=True, slots=True)
class DeliveryGateDecision:
    """
    The outcome of one :func:`evaluate_delivery` call.

    :param outcome: Either :data:`READY_FOR_HUMAN_MERGE` or
        :data:`NOT_READY`.
    :param reason_codes: Every violation found, in the fixed
        :data:`_REASON_CODE_ORDER` priority order. Empty exactly when
        ``outcome`` is :data:`READY_FOR_HUMAN_MERGE`. Normalized to a
        tuple in ``__post_init__``.
    :param candidate_digest: The candidate's declared digest, echoed
        back for traceability, or ``None`` when the input was too
        malformed to extract one.
    :param target_digest: The target's current digest, echoed back for
        traceability, or ``None`` when unavailable.
    :param reviewer_identity: The bound reviewer's durable identity, or
        ``None`` when unavailable/empty.
    :param reviewer_provider: The bound reviewer's provider family, or
        ``None`` when unavailable/empty.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    candidate_digest: str | None
    target_digest: str | None
    reviewer_identity: str | None
    reviewer_provider: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Validation helpers ───────────────────────────────────────────


def _is_valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None


def _is_canonical_path(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip():
        return False
    if value.startswith(("/", "\\")):
        return False
    if "\\" in value:
        return False
    if value.endswith("/"):
        return False
    segments = value.split("/")
    return all(segment not in ("", ".", "..") for segment in segments)


def _evidence_present(evidence: EvidenceRef) -> bool:
    return bool(evidence.kind) and bool(evidence.reference)


# ── Aggregate artifact-set digest ───────────────────────────────────


def _write_length_delimited_field(buf: bytearray, tag: bytes, value: bytes) -> None:
    """Append one domain-separated, length-delimited field to ``buf``.

    Both the field tag and its value are length-prefixed (4-byte and
    8-byte big-endian counts respectively) so no byte sequence built
    from two adjacent fields can ever collide with a different split
    of the same bytes across a different pair of fields — the
    classic ``"ab" + "" == "a" + "b"`` naive-concatenation ambiguity.
    """
    buf += len(tag).to_bytes(4, "big")
    buf += tag
    buf += len(value).to_bytes(8, "big")
    buf += value


def compute_artifact_set_digest(artifacts: Sequence[ArtifactRef]) -> str:
    """
    Recompute the aggregate digest for an artifact set.

    Pure function of ``artifacts`` alone: sorts by canonical path (so
    the result does not depend on the caller's ordering), then feeds
    each artifact's ``path``, ``sha256``, and ``size_bytes`` through
    domain-separated, length-delimited serialization
    (:func:`_write_length_delimited_field`) into one SHA-256 digest.

    :param artifacts: The artifact set to digest. Any ordering.
    :return: 64 lowercase hex characters.
    """
    ordered = sorted(artifacts, key=lambda artifact: artifact.path)
    buf = bytearray()
    _write_length_delimited_field(buf, b"domain", _ARTIFACT_SET_DIGEST_DOMAIN)
    _write_length_delimited_field(buf, b"count", str(len(ordered)).encode("ascii"))
    for artifact in ordered:
        _write_length_delimited_field(buf, b"path", artifact.path.encode("utf-8"))
        _write_length_delimited_field(buf, b"sha256", artifact.sha256.encode("utf-8"))
        _write_length_delimited_field(buf, b"size", str(artifact.size_bytes).encode("ascii"))
    return hashlib.sha256(bytes(buf)).hexdigest()


# ── Evaluation ───────────────────────────────────────────────────


def _collect_reason_codes(
    candidate: CandidateReceipt, review: ReviewReceipt, target: TargetSnapshot
) -> set[str]:
    codes: set[str] = set()

    artifacts = candidate.artifacts
    if len(artifacts) == 0:
        codes.add(EMPTY_ARTIFACT_SET)

    seen_paths: set[str] = set()
    for artifact in artifacts:
        if _is_canonical_path(artifact.path):
            if artifact.path in seen_paths:
                codes.add(DUPLICATE_ARTIFACT_PATH)
            else:
                seen_paths.add(artifact.path)
        else:
            codes.add(MALFORMED_ARTIFACT_PATH)

        if not _is_valid_sha256(artifact.sha256):
            codes.add(MALFORMED_ARTIFACT_SHA256)

        if artifact.size_bytes < 0:
            codes.add(NEGATIVE_ARTIFACT_SIZE)

    if compute_artifact_set_digest(artifacts) != candidate.candidate_digest:
        codes.add(CANDIDATE_DIGEST_MISMATCH)

    if not candidate.author_identity:
        codes.add(CANDIDATE_AUTHOR_IDENTITY_MISSING)

    if not _evidence_present(candidate.self_check_evidence):
        codes.add(SELF_CHECK_EVIDENCE_MISSING)
    elif not candidate.self_check_evidence.succeeded:
        codes.add(SELF_CHECK_FAILED)

    if not review.reviewer_identity:
        codes.add(REVIEWER_IDENTITY_MISSING)

    if not review.reviewer_provider:
        codes.add(REVIEWER_PROVIDER_MISSING)

    if (
        candidate.author_identity
        and review.reviewer_identity
        and review.reviewer_identity == candidate.author_identity
    ):
        codes.add(SAME_AUTHOR_REVIEWER)

    if not _evidence_present(review.review_evidence):
        codes.add(REVIEW_EVIDENCE_MISSING)

    if review.reviewed_candidate_digest != candidate.candidate_digest:
        codes.add(REVIEW_CANDIDATE_MISMATCH)

    if review.pre_tree_digest != review.post_tree_digest:
        codes.add(REVIEWER_MUTATED_TREE)

    if review.verdict != "APPROVE":
        codes.add(REVIEW_NOT_APPROVED)

    if target.current_target_digest != review.reviewed_target_digest:
        codes.add(TARGET_DRIFT)

    return codes


def _evaluate(
    candidate: CandidateReceipt, review: ReviewReceipt, target: TargetSnapshot
) -> DeliveryGateDecision:
    found = _collect_reason_codes(candidate, review, target)
    ordered_codes = tuple(code for code in _REASON_CODE_ORDER if code in found)
    outcome = NOT_READY if ordered_codes else READY_FOR_HUMAN_MERGE

    raw_candidate_digest = candidate.candidate_digest
    candidate_digest = raw_candidate_digest if isinstance(raw_candidate_digest, str) else None
    raw_target_digest = target.current_target_digest
    target_digest = raw_target_digest if isinstance(raw_target_digest, str) else None
    return DeliveryGateDecision(
        outcome=outcome,
        reason_codes=ordered_codes,
        candidate_digest=candidate_digest,
        target_digest=target_digest,
        reviewer_identity=review.reviewer_identity if review.reviewer_identity else None,
        reviewer_provider=review.reviewer_provider if review.reviewer_provider else None,
    )


def evaluate_delivery(
    candidate: CandidateReceipt, review: ReviewReceipt, target: TargetSnapshot
) -> DeliveryGateDecision:
    """
    Evaluate whether ``candidate`` is ready for human merge.

    Pure and total: never raises for any input, well-typed or not.
    Malformed/partial top-level arguments (wrong types, missing
    attributes) fail closed to a :data:`NOT_READY` decision carrying
    only :data:`MALFORMED_INPUT`, since no other check can be trusted
    once the input shape itself is unknown.

    :param candidate: The artifact set under review.
    :param review: The independent reviewer's bound verdict.
    :param target: The current state of the merge target.
    :return: A :class:`DeliveryGateDecision`. ``outcome`` is
        :data:`READY_FOR_HUMAN_MERGE` only when every invariant holds;
        otherwise it is :data:`NOT_READY` with one or more
        ``reason_codes`` explaining why.
    """
    try:
        return _evaluate(candidate, review, target)
    except (AttributeError, TypeError, ValueError):
        return DeliveryGateDecision(
            outcome=NOT_READY,
            reason_codes=(MALFORMED_INPUT,),
            candidate_digest=None,
            target_digest=None,
            reviewer_identity=None,
            reviewer_provider=None,
        )
