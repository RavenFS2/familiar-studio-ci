"""Tests for the FS-OMNI-10 ``ArtifactBoundDeliveryGate`` evaluator.

``evaluate_delivery`` is a pure, deterministic, fail-closed function: it
does no I/O, and every input is an immutable/frozen domain type. These
tests build small valid fixtures via the module's own
``compute_artifact_set_digest`` so the "happy path" never hardcodes a
digest, then perturb exactly one invariant per negative test.

Scope reminder (FS-OMNI-10, ``LANES.md``): this slice only reports
readiness for human merge. It performs no merge, persistence, Git
operation, or runner wiring, so none of that is exercised here.
"""

from __future__ import annotations

import dataclasses

import pytest

from omnigent.orchestration import artifact_bound_delivery_gate as gate

# ── Fixture builders ──────────────────────────────────────────────
#
# Defaults are mutually consistent (matching digests, matching tree
# digests, distinct author/reviewer) so a negative test only needs to
# override the one field it is exercising.


def _artifact(
    path: str = "src/module.py", sha256: str = "1" * 64, size_bytes: int = 10
) -> gate.ArtifactRef:
    return gate.ArtifactRef(path=path, sha256=sha256, size_bytes=size_bytes)


def _valid_artifacts() -> tuple[gate.ArtifactRef, ...]:
    return (
        _artifact(path="src/a.py", sha256="1" * 64, size_bytes=100),
        _artifact(path="src/b.py", sha256="2" * 64, size_bytes=50),
    )


def _candidate(
    artifacts: tuple[gate.ArtifactRef, ...] | None = None,
    digest: str | None = None,
    author: str = "author-x",
    self_check_ok: bool = True,
    self_check_reference: str = "ci-run-1",
) -> gate.CandidateReceipt:
    resolved_artifacts = _valid_artifacts() if artifacts is None else artifacts
    resolved_digest = (
        gate.compute_artifact_set_digest(resolved_artifacts) if digest is None else digest
    )
    return gate.CandidateReceipt(
        artifacts=resolved_artifacts,
        candidate_digest=resolved_digest,
        author_identity=author,
        self_check_evidence=gate.EvidenceRef(
            kind="self_check", reference=self_check_reference, succeeded=self_check_ok
        ),
    )


def _review(
    candidate: gate.CandidateReceipt,
    reviewer: str = "reviewer-y",
    provider: str = "anthropic",
    verdict: str = "APPROVE",
    tree_digest: str = "a" * 64,
    target_digest: str = "b" * 64,
    review_evidence_reference: str = "review-report-1",
) -> gate.ReviewReceipt:
    return gate.ReviewReceipt(
        reviewed_candidate_digest=candidate.candidate_digest,
        reviewed_target_digest=target_digest,
        verdict=verdict,
        reviewer_identity=reviewer,
        reviewer_provider=provider,
        review_evidence=gate.EvidenceRef(
            kind="review", reference=review_evidence_reference, succeeded=True
        ),
        pre_tree_digest=tree_digest,
        post_tree_digest=tree_digest,
    )


def _target(digest: str = "b" * 64) -> gate.TargetSnapshot:
    return gate.TargetSnapshot(current_target_digest=digest)


def _evaluate_defaults(**overrides: object) -> gate.DeliveryGateDecision:
    """Evaluate the fully-consistent default triple with one override.

    ``overrides`` keys are ``"candidate"``, ``"review"``, or ``"target"``;
    unset ones fall back to the mutually-consistent defaults.
    """
    candidate = overrides.get("candidate") or _candidate()
    review = overrides.get("review") or _review(candidate)
    target = overrides.get("target") or _target()
    return gate.evaluate_delivery(candidate, review, target)


# ── Happy path ─────────────────────────────────────────────────────


def test_ready_for_human_merge_when_every_invariant_holds() -> None:
    candidate = _candidate()
    review = _review(candidate)
    target = _target()

    decision = gate.evaluate_delivery(candidate, review, target)

    assert decision.outcome == gate.READY_FOR_HUMAN_MERGE
    assert decision.reason_codes == ()
    assert decision.candidate_digest == candidate.candidate_digest
    assert decision.target_digest == target.current_target_digest
    assert decision.reviewer_identity == review.reviewer_identity
    assert decision.reviewer_provider == review.reviewer_provider


def test_evaluate_delivery_is_deterministic_and_side_effect_free() -> None:
    candidate = _candidate()
    review = _review(candidate)
    target = _target()

    first = gate.evaluate_delivery(candidate, review, target)
    second = gate.evaluate_delivery(candidate, review, target)

    assert first == second


# ── compute_artifact_set_digest: domain-separated length-delimited ──


def test_compute_artifact_set_digest_is_order_independent() -> None:
    artifacts = _valid_artifacts()
    reversed_artifacts = tuple(reversed(artifacts))

    assert gate.compute_artifact_set_digest(artifacts) == gate.compute_artifact_set_digest(
        reversed_artifacts
    )


def test_compute_artifact_set_digest_avoids_naive_concatenation_collisions() -> None:
    # Under naive "path + sha256 + size" concatenation both artifacts
    # serialize to the same bytes ("ab" + "" + "0" == "a" + "b" + "0").
    # Domain-separated length-delimited encoding must not collide.
    left = (gate.ArtifactRef(path="ab", sha256="", size_bytes=0),)
    right = (gate.ArtifactRef(path="a", sha256="b", size_bytes=0),)

    assert gate.compute_artifact_set_digest(left) != gate.compute_artifact_set_digest(right)


def test_compute_artifact_set_digest_is_64_char_lowercase_hex() -> None:
    digest = gate.compute_artifact_set_digest(_valid_artifacts())

    assert len(digest) == 64
    assert digest == digest.lower()
    assert all(c in "0123456789abcdef" for c in digest)


# ── Digest / path / size / aggregate drift ──────────────────────────


def test_candidate_digest_mismatch_rejects() -> None:
    artifacts = _valid_artifacts()
    real_digest = gate.compute_artifact_set_digest(artifacts)
    wrong_digest = ("0" if real_digest[0] != "0" else "1") + real_digest[1:]
    candidate = _candidate(artifacts=artifacts, digest=wrong_digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert decision.reason_codes == (gate.CANDIDATE_DIGEST_MISMATCH,)


def test_artifact_path_drift_causes_aggregate_digest_mismatch() -> None:
    original = _valid_artifacts()
    stale_digest = gate.compute_artifact_set_digest(original)
    renamed = (
        gate.ArtifactRef(
            path="src/renamed.py", sha256=original[0].sha256, size_bytes=original[0].size_bytes
        ),
        original[1],
    )
    candidate = _candidate(artifacts=renamed, digest=stale_digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.CANDIDATE_DIGEST_MISMATCH in decision.reason_codes


def test_artifact_size_drift_causes_aggregate_digest_mismatch() -> None:
    original = _valid_artifacts()
    stale_digest = gate.compute_artifact_set_digest(original)
    resized = (
        gate.ArtifactRef(
            path=original[0].path, sha256=original[0].sha256, size_bytes=original[0].size_bytes + 1
        ),
        original[1],
    )
    candidate = _candidate(artifacts=resized, digest=stale_digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.CANDIDATE_DIGEST_MISMATCH in decision.reason_codes


def test_artifact_sha256_drift_causes_aggregate_digest_mismatch() -> None:
    original = _valid_artifacts()
    stale_digest = gate.compute_artifact_set_digest(original)
    redigested = (
        gate.ArtifactRef(
            path=original[0].path, sha256="9" * 64, size_bytes=original[0].size_bytes
        ),
        original[1],
    )
    candidate = _candidate(artifacts=redigested, digest=stale_digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.CANDIDATE_DIGEST_MISMATCH in decision.reason_codes


def test_artifact_set_membership_drift_causes_aggregate_digest_mismatch() -> None:
    original = _valid_artifacts()
    stale_digest = gate.compute_artifact_set_digest(original)
    shrunk = (original[0],)
    candidate = _candidate(artifacts=shrunk, digest=stale_digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.CANDIDATE_DIGEST_MISMATCH in decision.reason_codes


# ── Structural artifact validation ──────────────────────────────────


def test_empty_artifact_set_rejects() -> None:
    empty: tuple[gate.ArtifactRef, ...] = ()
    candidate = _candidate(artifacts=empty, digest=gate.compute_artifact_set_digest(empty))
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.EMPTY_ARTIFACT_SET in decision.reason_codes


def test_duplicate_artifact_path_rejects() -> None:
    duplicated = (
        _artifact(path="src/a.py", sha256="1" * 64, size_bytes=1),
        _artifact(path="src/a.py", sha256="2" * 64, size_bytes=2),
    )
    digest = gate.compute_artifact_set_digest(duplicated)
    candidate = _candidate(artifacts=duplicated, digest=digest)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.DUPLICATE_ARTIFACT_PATH in decision.reason_codes


def test_malformed_artifact_path_rejects() -> None:
    malformed = (_artifact(path="", sha256="1" * 64, size_bytes=1),)
    candidate = _candidate(artifacts=malformed, digest=gate.compute_artifact_set_digest(malformed))
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.MALFORMED_ARTIFACT_PATH in decision.reason_codes


def test_malformed_artifact_sha256_rejects() -> None:
    malformed = (_artifact(path="src/a.py", sha256="not-a-sha256", size_bytes=1),)
    candidate = _candidate(artifacts=malformed, digest=gate.compute_artifact_set_digest(malformed))
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.MALFORMED_ARTIFACT_SHA256 in decision.reason_codes


def test_negative_artifact_size_rejects() -> None:
    negative = (_artifact(path="src/a.py", sha256="1" * 64, size_bytes=-1),)
    candidate = _candidate(artifacts=negative, digest=gate.compute_artifact_set_digest(negative))
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.NEGATIVE_ARTIFACT_SIZE in decision.reason_codes


# ── Self-check evidence ──────────────────────────────────────────────


def test_missing_self_check_evidence_rejects() -> None:
    candidate = _candidate(self_check_reference="")
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.SELF_CHECK_EVIDENCE_MISSING in decision.reason_codes


def test_failed_self_check_evidence_rejects() -> None:
    candidate = _candidate(self_check_ok=False)
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.SELF_CHECK_FAILED in decision.reason_codes


# ── Reviewer identity, provider, and independence ─────────────────


def test_missing_reviewer_identity_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, reviewer="")

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.REVIEWER_IDENTITY_MISSING in decision.reason_codes


def test_missing_reviewer_provider_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, provider="")

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.REVIEWER_PROVIDER_MISSING in decision.reason_codes


def test_same_author_reviewer_rejects() -> None:
    candidate = _candidate(author="shared-identity")
    review = _review(candidate, reviewer="shared-identity")

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.SAME_AUTHOR_REVIEWER in decision.reason_codes


def test_missing_candidate_author_identity_rejects() -> None:
    candidate = _candidate(author="")
    review = _review(candidate)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.CANDIDATE_AUTHOR_IDENTITY_MISSING in decision.reason_codes


# ── Review evidence, binding, mutation guard, verdict ────────────────


def test_missing_review_evidence_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, review_evidence_reference="")

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.REVIEW_EVIDENCE_MISSING in decision.reason_codes


def test_stale_review_bound_to_old_candidate_digest_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate)
    stale_review = dataclasses.replace(review, reviewed_candidate_digest="9" * 64)

    decision = gate.evaluate_delivery(candidate, stale_review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.REVIEW_CANDIDATE_MISMATCH in decision.reason_codes


def test_reviewer_tree_mutation_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, tree_digest="a" * 64)
    mutated_review = dataclasses.replace(review, post_tree_digest="f" * 64)

    decision = gate.evaluate_delivery(candidate, mutated_review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.REVIEWER_MUTATED_TREE in decision.reason_codes


def test_non_approve_verdict_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, verdict="CHANGES_REQUESTED")

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert decision.outcome == gate.NOT_READY
    assert gate.REVIEW_NOT_APPROVED in decision.reason_codes


@pytest.mark.parametrize("verdict", ["approve", "Approve", "", "APPROVED", "REJECT"])
def test_non_exact_approve_verdict_rejects(verdict: str) -> None:
    candidate = _candidate()
    review = _review(candidate, verdict=verdict)

    decision = gate.evaluate_delivery(candidate, review, _target())

    assert gate.REVIEW_NOT_APPROVED in decision.reason_codes


# ── Target drift ─────────────────────────────────────────────────────


def test_target_drift_rejects() -> None:
    candidate = _candidate()
    review = _review(candidate, target_digest="b" * 64)
    target = _target(digest="c" * 64)

    decision = gate.evaluate_delivery(candidate, review, target)

    assert decision.outcome == gate.NOT_READY
    assert gate.TARGET_DRIFT in decision.reason_codes


# ── Fail-closed on unknown/malformed/partial top-level input ─────────


def test_malformed_top_level_input_fails_closed() -> None:
    class _NotAReceipt:
        pass

    decision = gate.evaluate_delivery(_NotAReceipt(), _NotAReceipt(), _NotAReceipt())  # type: ignore[arg-type]

    assert decision.outcome == gate.NOT_READY
    assert decision.reason_codes == (gate.MALFORMED_INPUT,)
    assert decision.candidate_digest is None
    assert decision.target_digest is None
    assert decision.reviewer_identity is None
    assert decision.reviewer_provider is None


# ── Stable multi-error ordering ───────────────────────────────────────


def test_reason_codes_are_stable_and_canonically_ordered_regardless_of_input_order() -> None:
    bad_sha_artifact = _artifact(path="src/a.py", sha256="not-a-valid-sha256", size_bytes=-5)
    negative_size_artifact = _artifact(path="src/b.py", sha256="2" * 64, size_bytes=3)
    order_a = (bad_sha_artifact, negative_size_artifact)
    order_b = (negative_size_artifact, bad_sha_artifact)

    decisions = []
    for artifacts in (order_a, order_b):
        candidate = _candidate(artifacts=artifacts, digest="0" * 64)
        review = _review(candidate, verdict="REJECT", target_digest="b" * 64)
        target = _target(digest="f" * 64)
        decisions.append(gate.evaluate_delivery(candidate, review, target))

    assert decisions[0].reason_codes == decisions[1].reason_codes
    expected = (
        gate.MALFORMED_ARTIFACT_SHA256,
        gate.NEGATIVE_ARTIFACT_SIZE,
        gate.CANDIDATE_DIGEST_MISMATCH,
        gate.REVIEW_NOT_APPROVED,
        gate.TARGET_DRIFT,
    )
    assert decisions[0].reason_codes == expected
    assert decisions[0].outcome == gate.NOT_READY


# ── Immutability of domain types ──────────────────────────────────────


def test_artifact_ref_is_frozen() -> None:
    artifact = _artifact()

    with pytest.raises(dataclasses.FrozenInstanceError):
        artifact.path = "other.py"  # type: ignore[misc]


def test_candidate_receipt_is_frozen() -> None:
    candidate = _candidate()

    with pytest.raises(dataclasses.FrozenInstanceError):
        candidate.candidate_digest = "0" * 64  # type: ignore[misc]


def test_review_receipt_is_frozen() -> None:
    candidate = _candidate()
    review = _review(candidate)

    with pytest.raises(dataclasses.FrozenInstanceError):
        review.verdict = "REJECT"  # type: ignore[misc]


def test_target_snapshot_is_frozen() -> None:
    target = _target()

    with pytest.raises(dataclasses.FrozenInstanceError):
        target.current_target_digest = "0" * 64  # type: ignore[misc]


def test_delivery_gate_decision_is_frozen() -> None:
    decision = gate.evaluate_delivery(_candidate(), _review(_candidate()), _target())

    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.outcome = gate.NOT_READY  # type: ignore[misc]


def test_candidate_receipt_normalizes_artifact_list_to_tuple() -> None:
    artifacts_list = list(_valid_artifacts())
    candidate = gate.CandidateReceipt(
        artifacts=artifacts_list,  # type: ignore[arg-type]
        candidate_digest=gate.compute_artifact_set_digest(artifacts_list),
        author_identity="author-x",
        self_check_evidence=gate.EvidenceRef(kind="self_check", reference="r1", succeeded=True),
    )

    assert isinstance(candidate.artifacts, tuple)


def test_delivery_gate_decision_normalizes_reason_codes_to_tuple() -> None:
    decision = gate.DeliveryGateDecision(
        outcome=gate.NOT_READY,
        reason_codes=[gate.TARGET_DRIFT],  # type: ignore[arg-type]
        candidate_digest=None,
        target_digest=None,
        reviewer_identity=None,
        reviewer_provider=None,
    )

    assert isinstance(decision.reason_codes, tuple)


# ── Package re-exports ─────────────────────────────────────────────


def test_package_reexports_public_api() -> None:
    from omnigent import orchestration

    assert orchestration.evaluate_delivery is gate.evaluate_delivery
    assert orchestration.ArtifactRef is gate.ArtifactRef
    assert orchestration.CandidateReceipt is gate.CandidateReceipt
    assert orchestration.ReviewReceipt is gate.ReviewReceipt
    assert orchestration.TargetSnapshot is gate.TargetSnapshot
    assert orchestration.DeliveryGateDecision is gate.DeliveryGateDecision
    assert orchestration.EvidenceRef is gate.EvidenceRef
