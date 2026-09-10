"""Best-of-N winner selection from pairwise verifier judgments.

The pattern is from omp-best-of (wolfiesch/omp-best-of, MIT): generate N
candidate solutions in isolated worktrees, have an LLM-as-verifier judge them,
and pick the winner. omp-best-of is a TS/Bun framework coupled to Oh My Pi
sessions and a pinned Python verifier, so its code is not drop-in; FS already
owns the isolation + orchestration side (polly's ``fanout`` runs one worktree
per candidate). What FS lacks — and what this module is — is the pure decision
core: given the verifier's pairwise judgments, deterministically rank the
candidates and pick the winner.

The selection follows omp-best-of's sampled backend (probabilistic pivot
tournament, credited to Kwok et al., arXiv:2607.05391):

1. Exclude invalid candidates first — a non-zero exit or an uncapturable patch
   removes a candidate before ranking, no matter how a verifier scored it.
2. Rank the rest by their **weakest head-to-head win probability** (maximin):
   the winner is the candidate whose worst matchup is least bad. Maximin is
   robust to majority (Condorcet) cycles that a naive win-count would mishandle.
3. Break ties by **expected win probability** (mean across opponents).

Pure and deterministic: it makes no model calls and holds no state. Feeding it
pairwise probabilities from any verifier (or from a live judge) is the caller's
job; a missing pair defaults to 0.5 (no information = a coin flip).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Candidate:
    """One candidate solution to be ranked.

    :param id: Stable candidate id.
    :param valid: Whether the candidate is eligible for ranking. A non-zero
        exit or an uncapturable patch sets this ``False`` and excludes it.
    :param exclude_reason: Why an invalid candidate was excluded, for the report.
    """

    id: str
    valid: bool = True
    exclude_reason: str | None = None


@dataclass(frozen=True)
class RankedCandidate:
    """A ranked candidate with its tournament statistics."""

    id: str
    worst_case: float
    expected: float
    rank: int


@dataclass(frozen=True)
class BestOfNResult:
    """The outcome of a best-of-N selection.

    :param winner: The winning candidate id, or ``None`` when none is eligible.
    :param ranking: All eligible candidates, best first.
    :param excluded: ``(id, reason)`` for candidates dropped before ranking.
    """

    winner: str | None
    ranking: tuple[RankedCandidate, ...]
    excluded: tuple[tuple[str, str], ...]


# No-information default for a pair the verifier did not judge: a coin flip.
_DEFAULT_PROB = 0.5


def _win_prob(pairwise: dict[tuple[str, str], float], i: str, j: str) -> float:
    """P(i beats j), defaulting a missing pair to 0.5 (and its mirror)."""
    if (i, j) in pairwise:
        return pairwise[(i, j)]
    if (j, i) in pairwise:
        return 1.0 - pairwise[(j, i)]
    return _DEFAULT_PROB


def select_best(
    candidates: list[Candidate],
    pairwise: dict[tuple[str, str], float],
) -> BestOfNResult:
    """Pick the best of N candidates from pairwise win probabilities.

    :param candidates: The candidates; invalid ones are excluded before ranking.
    :param pairwise: ``{(i, j): P(i beats j)}``. A missing pair defaults to
        0.5; the mirror ``(j, i)`` is derived as ``1 - P`` when only one is given.
    :returns: A :class:`BestOfNResult` (winner, full ranking, exclusions).
    """
    eligible = [c for c in candidates if c.valid]
    excluded = tuple((c.id, c.exclude_reason or "excluded") for c in candidates if not c.valid)
    if not eligible:
        return BestOfNResult(winner=None, ranking=(), excluded=excluded)
    if len(eligible) == 1:
        only = eligible[0]
        ranked = RankedCandidate(id=only.id, worst_case=1.0, expected=1.0, rank=1)
        return BestOfNResult(winner=only.id, ranking=(ranked,), excluded=excluded)

    ids = [c.id for c in eligible]
    stats: list[tuple[str, float, float]] = []
    for i in ids:
        probs = [_win_prob(pairwise, i, j) for j in ids if j != i]
        worst_case = min(probs)
        expected = sum(probs) / len(probs)
        stats.append((i, worst_case, expected))

    # Maximin on the weakest head-to-head, then expected win probability. The
    # id is the final, stable tie-break so the result is fully deterministic.
    stats.sort(key=lambda s: (-s[1], -s[2], s[0]))
    ranking = tuple(
        RankedCandidate(id=i, worst_case=wc, expected=ex, rank=rank)
        for rank, (i, wc, ex) in enumerate(stats, start=1)
    )
    return BestOfNResult(winner=ranking[0].id, ranking=ranking, excluded=excluded)
