"""Debate-review reconciliation — merge two reviewers into agreed/contested.

The protocol is from review-skills (amElnagdy/review-skills, MIT): a main
reviewer raises findings, a debate reviewer refutes them by citing specific
code, and the final call marks each finding AGREED (stands) or CONTESTED (one
reviewer disputes it), dropping findings below a confidence threshold before
posting. review-skills ships Node code tied to GitHub/GitLab PR APIs, so the
code is not drop-in; FS already runs cross-vendor review (polly's
``cross-review``). What is missing — and what this module is — is the pure
reconciliation core: given two independent reviewers' findings and the debate
reviewer's refutations, produce the merged verdict.

Reconciliation, per finding key ``(file, line, normalized-claim)``:

- Findings the two reviewers independently raise are deduped into one key; the
  supporting reviewers are recorded.
- A key that any reviewer refutes becomes :data:`ReviewStatus.CONTESTED`,
  carrying both the supporting and refuting reasoning; otherwise it is
  :data:`ReviewStatus.AGREED`.
- A key whose strongest supporting confidence is below the threshold is dropped
  before it reaches the output — low-confidence noise never posts.

Pure and deterministic: no model calls, no state. Producing the findings and
refutations (from any two vendors, or a live debate) is the caller's job.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# Default confidence floor for a finding to survive reconciliation.
DEFAULT_CONFIDENCE_THRESHOLD = 0.5


class ReviewStatus(str, Enum):
    """Whether the reviewers agreed on a finding or disputed it."""

    AGREED = "agreed"
    CONTESTED = "contested"


@dataclass(frozen=True)
class Finding:
    """One reviewer's raised finding.

    :param reviewer: Who raised it (e.g. a vendor/lane id).
    :param file: Repo-relative file the finding is about.
    :param line: 1-indexed line the finding anchors to.
    :param claim: A short claim; normalised for dedup so two reviewers phrasing
        the same issue collapse to one key.
    :param confidence: 0..1 confidence.
    :param detail: Optional longer explanation.
    """

    reviewer: str
    file: str
    line: int
    claim: str
    confidence: float
    detail: str = ""


@dataclass(frozen=True)
class Refutation:
    """A debate reviewer disputing a finding by citing code.

    :param reviewer: Who refutes.
    :param file: The disputed finding's file.
    :param line: The disputed finding's line.
    :param claim: The disputed finding's claim (matched after normalisation).
    :param reason: Why it is refuted (should cite specific code).
    """

    reviewer: str
    file: str
    line: int
    claim: str
    reason: str


@dataclass(frozen=True)
class ReconciledFinding:
    """The merged verdict for one finding key."""

    file: str
    line: int
    claim: str
    status: ReviewStatus
    confidence: float
    supporters: tuple[str, ...]
    refuters: tuple[str, ...]
    details: tuple[str, ...]


@dataclass(frozen=True)
class ReviewResult:
    """The full reconciliation outcome."""

    findings: tuple[ReconciledFinding, ...]
    dropped_below_threshold: tuple[tuple[str, int, str], ...]

    @property
    def agreed(self) -> tuple[ReconciledFinding, ...]:
        return tuple(f for f in self.findings if f.status is ReviewStatus.AGREED)

    @property
    def contested(self) -> tuple[ReconciledFinding, ...]:
        return tuple(f for f in self.findings if f.status is ReviewStatus.CONTESTED)


def _normalize_claim(claim: str) -> str:
    """Lowercase, collapse whitespace — so trivially-different phrasings of the
    same claim dedup to one key."""
    return " ".join(claim.lower().split())


def _key(file: str, line: int, claim: str) -> tuple[str, int, str]:
    return (file.strip(), int(line), _normalize_claim(claim))


def reconcile(
    findings: list[Finding],
    refutations: list[Refutation] | None = None,
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> ReviewResult:
    """Merge two reviewers' findings into agreed/contested verdicts.

    :param findings: All findings from all reviewers.
    :param refutations: The debate reviewer's disputes; ``None`` means none.
    :param confidence_threshold: Findings whose strongest supporting confidence
        is below this are dropped before output.
    :returns: The :class:`ReviewResult`.
    """
    refutations = refutations or []
    refuters_by_key: dict[tuple[str, int, str], list[str]] = {}
    for r in refutations:
        refuters_by_key.setdefault(_key(r.file, r.line, r.claim), []).append(r.reviewer)

    # Group findings by key, preserving first-seen order for determinism.
    grouped: dict[tuple[str, int, str], list[Finding]] = {}
    order: list[tuple[str, int, str]] = []
    for f in findings:
        k = _key(f.file, f.line, f.claim)
        if k not in grouped:
            grouped[k] = []
            order.append(k)
        grouped[k].append(f)

    reconciled: list[ReconciledFinding] = []
    dropped: list[tuple[str, int, str]] = []
    for k in order:
        group = grouped[k]
        max_conf = max(f.confidence for f in group)
        if max_conf < confidence_threshold:
            dropped.append(k)
            continue
        supporters = _unique_in_order(f.reviewer for f in group)
        refuters = _unique_in_order(refuters_by_key.get(k, []))
        status = ReviewStatus.CONTESTED if refuters else ReviewStatus.AGREED
        details = tuple(f.detail for f in group if f.detail)
        file, line, _norm = k
        reconciled.append(
            ReconciledFinding(
                file=file,
                line=line,
                claim=group[0].claim,
                status=status,
                confidence=max_conf,
                supporters=supporters,
                refuters=refuters,
                details=details,
            )
        )
    # Stable, readable output order: by file then line.
    reconciled.sort(key=lambda f: (f.file, f.line, f.claim))
    return ReviewResult(findings=tuple(reconciled), dropped_below_threshold=tuple(dropped))


def _unique_in_order(items) -> tuple[str, ...]:  # type: ignore[no-untyped-def]
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return tuple(out)
