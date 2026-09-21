"""Readiness rungs that must never collapse into one percentage.

A slice of this platform was reported at 92-95% complete while the
riskiest production gate had not run once. The number was not a lie about
arithmetic — it was a lie about *which question* had been answered. Six
distinct questions were being summed into one:

    code written  <  tests passed  <  review accepted  <
    in main  <  deployed  <  user scenario verified

Each rung answers a different question, each needs a different kind of
evidence, and no amount of evidence for a lower rung says anything about
a higher one. A suite going green proves nothing about a deployment; a
merge into main proves nothing about a user scenario.

Complementary to two neighbouring kernels and overlapping neither:
:mod:`omnigent.orchestration.evidence_tier` grades how *independent* one
piece of evidence is, and
:mod:`omnigent.orchestration.artifact_bound_delivery_gate` asks whether
the receipts for one delivery are present. This module asks *how far up
the delivery a body of evidence actually reaches*.

Two rules keep it honest:

- the ladder is climbed, not jumped: a deployment receipt with no review
  behind it establishes nothing, because the rung below it is the thing
  that makes the one above meaningful;
- the top rungs cannot be established by a report. ``deployed`` and
  ``scenario_verified`` need a platform-observed receipt, never an
  agent's claim that it shipped.

And one refusal: :func:`summarize` will not emit a single readiness
percentage while the top rungs hold no evidence at all. Zero percent and
"nobody ever looked" are different answers; printing either one as a
number invites exactly the report this module exists to prevent.

Pure and total: no I/O, no clock, no persistence. Unknown kinds, unknown
provenance and unknown rungs all fail closed.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from omnigent.orchestration.task_acceptance import (
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
)

__all__ = [
    "AUTHORED_CHANGE",
    "CANONICAL_ANCESTRY",
    "CHECK_RUN",
    "DEPLOYED",
    "DEPLOYMENT_RECEIPT",
    "END_TO_END_CHECK",
    "IN_MAIN",
    "MISSING_CODES",
    "MISSING_DEPLOYED",
    "MISSING_IN_MAIN",
    "MISSING_REVIEW_ACCEPTED",
    "MISSING_SCENARIO_VERIFIED",
    "MISSING_TESTS_PASSED",
    "MISSING_WRITTEN",
    "NOTHING_COUNTED",
    "NOTHING_ESTABLISHED",
    "NO_ARTIFACT",
    "NO_TOP_RUNG_EVIDENCE",
    "PROVENANCE_AGENT_REPORTED",
    "PROVENANCE_HUMAN_ATTESTED",
    "PROVENANCE_PLATFORM_OBSERVED",
    "REVIEW_ACCEPTED",
    "REVIEW_VERDICT",
    "RUNGS",
    "RUNG_SPECS",
    "SCENARIO_VERIFIED",
    "TESTS_PASSED",
    "TOP_RUNGS",
    "UNKNOWN_RUNG",
    "WEAK_PROVENANCE",
    "WRITTEN",
    "LadderSummary",
    "ReadinessEvidence",
    "RungSpec",
    "established_rungs",
    "establishes",
    "highest_established",
    "missing_for",
    "summarize",
]

# ── Rungs, lowest first ──────────────────────────────────────────

WRITTEN = "written"
TESTS_PASSED = "tests_passed"
REVIEW_ACCEPTED = "review_accepted"
IN_MAIN = "in_main"
DEPLOYED = "deployed"
SCENARIO_VERIFIED = "scenario_verified"

RUNGS: tuple[str, ...] = (
    WRITTEN,
    TESTS_PASSED,
    REVIEW_ACCEPTED,
    IN_MAIN,
    DEPLOYED,
    SCENARIO_VERIFIED,
)

#: The rungs a completion percentage is routinely mistaken for. When
#: nothing on record touches either of them, no single number describes
#: readiness and :func:`summarize` says so instead of computing one.
TOP_RUNGS: tuple[str, ...] = (DEPLOYED, SCENARIO_VERIFIED)

#: What :func:`highest_established` returns when not even ``written``
#: stands. Deliberately not ``""`` and not ``written``: "nothing is on
#: record" must be legible as its own answer.
NOTHING_ESTABLISHED = "nothing_established"

# ── Evidence kinds ───────────────────────────────────────────────

AUTHORED_CHANGE = "authored_change"
CHECK_RUN = "check_run"
REVIEW_VERDICT = "review_verdict"
CANONICAL_ANCESTRY = "canonical_ancestry"
DEPLOYMENT_RECEIPT = "deployment_receipt"
END_TO_END_CHECK = "end_to_end_check"

# ── Reason codes ─────────────────────────────────────────────────

MISSING_WRITTEN = "MISSING_WRITTEN"
MISSING_TESTS_PASSED = "MISSING_TESTS_PASSED"
MISSING_REVIEW_ACCEPTED = "MISSING_REVIEW_ACCEPTED"
MISSING_IN_MAIN = "MISSING_IN_MAIN"
MISSING_DEPLOYED = "MISSING_DEPLOYED"
MISSING_SCENARIO_VERIFIED = "MISSING_SCENARIO_VERIFIED"

#: Evidence of the right kind was offered but produced by an actor the
#: rung does not accept — a claim where an observation is required.
WEAK_PROVENANCE = "WEAK_PROVENANCE"
#: Evidence of the right kind carried no receipt to point at, which makes
#: it indistinguishable from an assertion.
NO_ARTIFACT = "NO_ARTIFACT"
#: The caller asked about a rung that does not exist.
UNKNOWN_RUNG = "UNKNOWN_RUNG"
#: Neither top rung has a single piece of evidence behind it.
NO_TOP_RUNG_EVIDENCE = "NO_TOP_RUNG_EVIDENCE"
#: Nothing was summarized at all.
NOTHING_COUNTED = "NOTHING_COUNTED"

MISSING_CODES: dict[str, str] = {
    WRITTEN: MISSING_WRITTEN,
    TESTS_PASSED: MISSING_TESTS_PASSED,
    REVIEW_ACCEPTED: MISSING_REVIEW_ACCEPTED,
    IN_MAIN: MISSING_IN_MAIN,
    DEPLOYED: MISSING_DEPLOYED,
    SCENARIO_VERIFIED: MISSING_SCENARIO_VERIFIED,
}

_OBSERVED = frozenset({PROVENANCE_PLATFORM_OBSERVED, PROVENANCE_HUMAN_ATTESTED})
_ANY_PROVENANCE = frozenset(
    {PROVENANCE_AGENT_REPORTED, PROVENANCE_PLATFORM_OBSERVED, PROVENANCE_HUMAN_ATTESTED}
)


@dataclass(frozen=True, slots=True)
class ReadinessEvidence:
    """One observation offered towards a rung.

    :param kind: What was observed, e.g. :data:`DEPLOYMENT_RECEIPT`.
    :param provenance: Who stands behind it — one of the task-acceptance
        provenance tiers (``agent_reported``, ``platform_observed``,
        ``human_attested``). Anything else is unusable.
    :param artifact: Reference to the receipt itself (a run id, a commit
        sha, a deployment record). Required: an observation nobody can
        look up is a claim.
    """

    kind: str
    provenance: str
    artifact: str = ""


@dataclass(frozen=True, slots=True)
class RungSpec:
    """What it takes to establish one rung.

    :param rung: The rung this specification governs.
    :param evidence_kind: The one kind of evidence that can establish it.
    :param accepted_provenance: The tiers whose word is good enough.
    """

    rung: str
    evidence_kind: str
    accepted_provenance: frozenset[str]


#: The ladder itself. ``written`` accepts the producer's own word — that
#: a change exists is the one thing an author can say for itself. Every
#: rung above needs somebody else: a check the platform ran, a verdict a
#: person gave, an ancestry the platform resolved, a deployment and an
#: end-to-end run the platform observed.
RUNG_SPECS: dict[str, RungSpec] = {
    WRITTEN: RungSpec(WRITTEN, AUTHORED_CHANGE, _ANY_PROVENANCE),
    TESTS_PASSED: RungSpec(TESTS_PASSED, CHECK_RUN, _OBSERVED),
    REVIEW_ACCEPTED: RungSpec(REVIEW_ACCEPTED, REVIEW_VERDICT, _OBSERVED),
    IN_MAIN: RungSpec(IN_MAIN, CANONICAL_ANCESTRY, frozenset({PROVENANCE_PLATFORM_OBSERVED})),
    DEPLOYED: RungSpec(DEPLOYED, DEPLOYMENT_RECEIPT, frozenset({PROVENANCE_PLATFORM_OBSERVED})),
    SCENARIO_VERIFIED: RungSpec(SCENARIO_VERIFIED, END_TO_END_CHECK, _OBSERVED),
}


@dataclass(frozen=True, slots=True)
class LadderSummary:
    """Per-rung counts over a body of work, and the number it refuses.

    :param counted: How many items were summarized.
    :param by_highest_rung: Items keyed by the highest rung each one
        reached, :data:`NOTHING_ESTABLISHED` included. The shape a report
        should print: six counts, not one average.
    :param established_counts: For every rung, how many items reached at
        least that far. ``0`` for a rung nothing has evidence for — which
        is the fact a completion percentage hides.
    :param readiness_rate: Items reaching ``target_rung`` over items
        counted, or ``None`` whenever a single number would mislead. Read
        ``reason_codes`` to find out which refusal applied.
    :param reason_codes: Why no rate was emitted; empty exactly when
        ``readiness_rate`` is not ``None``.
    :param target_rung: The rung the rate was asked about, echoed back.
    """

    counted: int
    by_highest_rung: dict[str, int] = field(default_factory=dict)
    established_counts: dict[str, int] = field(default_factory=dict)
    readiness_rate: float | None = None
    reason_codes: tuple[str, ...] = ()
    target_rung: str = SCENARIO_VERIFIED


def _usable(evidence: object) -> bool:
    """Return whether an item is readable at all."""
    return (
        isinstance(evidence, ReadinessEvidence)
        and isinstance(evidence.kind, str)
        and isinstance(evidence.provenance, str)
    )


def establishes(evidence: ReadinessEvidence, rung: str) -> bool:
    """Decide whether one piece of evidence establishes one rung.

    :param evidence: The observation offered.
    :param rung: The rung in question.
    :returns: ``True`` only when the kind matches the rung, the
        provenance is one the rung accepts, and a receipt reference is
        present. Unknown rungs are never established.
    """
    spec = RUNG_SPECS.get(rung)
    if spec is None or not _usable(evidence):
        return False
    return (
        evidence.kind == spec.evidence_kind
        and evidence.provenance in spec.accepted_provenance
        and bool((evidence.artifact or "").strip())
    )


def established_rungs(evidence: Iterable[ReadinessEvidence]) -> frozenset[str]:
    """Return every rung the evidence establishes on its own merits.

    Rung-by-rung and order-free: this does NOT apply the climb rule, so a
    deployment receipt with no review behind it still shows up here.
    :func:`highest_established` is what applies the ladder.

    :param evidence: The observations offered.
    :returns: The set of established rungs.
    """
    items = tuple(evidence or ())
    return frozenset(rung for rung in RUNGS if any(establishes(item, rung) for item in items))


def highest_established(evidence: Iterable[ReadinessEvidence]) -> str:
    """Return how far up the ladder the evidence actually reaches.

    The ladder is climbed, never jumped: the walk stops at the first rung
    with no evidence, so a deployment nobody reviewed does not read as
    deployed.

    :param evidence: The observations offered.
    :returns: A rung from :data:`RUNGS`, or :data:`NOTHING_ESTABLISHED`
        when not even ``written`` stands.
    """
    established = established_rungs(evidence)
    reached = NOTHING_ESTABLISHED
    for rung in RUNGS:
        if rung not in established:
            break
        reached = rung
    return reached


def missing_for(target_rung: str, evidence: Iterable[ReadinessEvidence]) -> tuple[str, ...]:
    """Say what stands between the evidence and a target rung.

    :param target_rung: The rung the caller wants to claim.
    :param evidence: The observations offered.
    :returns: One :data:`MISSING_CODES` entry per unestablished rung up to
        and including the target, in ladder order, followed by
        :data:`WEAK_PROVENANCE` and/or :data:`NO_ARTIFACT` when evidence
        of the right kind was offered but could not count. Empty exactly
        when the target is reached. An unknown target is
        ``(UNKNOWN_RUNG,)`` — never an empty tuple, which would read as
        "nothing missing".
    """
    if target_rung not in RUNG_SPECS:
        return (UNKNOWN_RUNG,)
    items = tuple(item for item in (evidence or ()) if _usable(item))
    established = established_rungs(items)
    codes: list[str] = []
    weak = False
    unreferenced = False
    for rung in RUNGS:
        if rung in established:
            if rung == target_rung:
                break
            continue
        codes.append(MISSING_CODES[rung])
        spec = RUNG_SPECS[rung]
        for item in items:
            if item.kind != spec.evidence_kind:
                continue
            if not (item.artifact or "").strip():
                unreferenced = True
            elif item.provenance not in spec.accepted_provenance:
                weak = True
        if rung == target_rung:
            break
    if weak:
        codes.append(WEAK_PROVENANCE)
    if unreferenced:
        codes.append(NO_ARTIFACT)
    return tuple(codes)


def summarize(
    items: Sequence[Iterable[ReadinessEvidence]],
    *,
    target_rung: str = SCENARIO_VERIFIED,
) -> LadderSummary:
    """Count a body of work rung by rung, and refuse to average it away.

    The refusal is the point. When no item carries evidence for either
    top rung, there is no observation channel for deployment or user
    scenarios at all — so the honest answer is "unknown", not "0%", and
    certainly not the completion rate standing in for it.

    :param items: One iterable of evidence per unit of work.
    :param target_rung: The rung a rate would be about.
    :returns: The :class:`LadderSummary`.
    """
    by_highest: dict[str, int] = {}
    established_counts: dict[str, int] = dict.fromkeys(RUNGS, 0)
    reached_target = 0
    counted = 0
    for evidence in items or ():
        counted += 1
        established = established_rungs(evidence)
        for rung in RUNGS:
            if rung in established:
                established_counts[rung] += 1
        highest = highest_established(evidence)
        by_highest[highest] = by_highest.get(highest, 0) + 1
        if target_rung in RUNG_SPECS and RUNGS.index(target_rung) <= (
            RUNGS.index(highest) if highest in RUNG_SPECS else -1
        ):
            reached_target += 1

    codes: list[str] = []
    if target_rung not in RUNG_SPECS:
        codes.append(UNKNOWN_RUNG)
    if not counted:
        codes.append(NOTHING_COUNTED)
    if not any(established_counts[rung] for rung in TOP_RUNGS):
        codes.append(NO_TOP_RUNG_EVIDENCE)
    return LadderSummary(
        counted=counted,
        by_highest_rung=by_highest,
        established_counts=established_counts,
        readiness_rate=None if codes else reached_target / counted,
        reason_codes=tuple(codes),
        target_rung=target_rung,
    )
