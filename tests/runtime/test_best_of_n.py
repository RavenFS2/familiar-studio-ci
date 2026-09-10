"""Tests for best-of-N pairwise-tournament selection (best_of_n.py)."""

from __future__ import annotations

from omnigent.runtime.best_of_n import Candidate, select_best


def _cands(*ids: str) -> list[Candidate]:
    return [Candidate(id=i) for i in ids]


class TestSelection:
    def test_no_eligible_candidates(self) -> None:
        res = select_best([Candidate(id="a", valid=False, exclude_reason="exit 1")], {})
        assert res.winner is None
        assert res.ranking == ()
        assert res.excluded == (("a", "exit 1"),)

    def test_single_candidate_wins(self) -> None:
        res = select_best(_cands("a"), {})
        assert res.winner == "a"
        assert len(res.ranking) == 1

    def test_clear_dominant_winner(self) -> None:
        # a beats both b and c decisively.
        pw = {("a", "b"): 0.9, ("a", "c"): 0.8, ("b", "c"): 0.5}
        res = select_best(_cands("a", "b", "c"), pw)
        assert res.winner == "a"
        assert [r.id for r in res.ranking][0] == "a"

    def test_maximin_beats_naive_winrate_on_cycle(self) -> None:
        # Rock-paper-scissors cycle: a>b, b>c, c>a, each 0.8. All have the same
        # mean win prob; maximin still yields a stable, deterministic winner
        # rather than crashing or picking arbitrarily by mean alone.
        pw = {("a", "b"): 0.8, ("b", "c"): 0.8, ("c", "a"): 0.8}
        res = select_best(_cands("a", "b", "c"), pw)
        assert res.winner in {"a", "b", "c"}
        # Every candidate's worst case is 0.2 (the leg it loses); deterministic
        # tie-break by expected then id.
        assert all(abs(r.worst_case - 0.2) < 1e-9 for r in res.ranking)
        assert res.winner == "a"  # id tie-break

    def test_excluded_before_ranking(self) -> None:
        cands = [
            Candidate(id="a"),
            Candidate(id="b", valid=False, exclude_reason="uncapturable patch"),
            Candidate(id="c"),
        ]
        pw = {("a", "c"): 0.7}
        res = select_best(cands, pw)
        assert ("b", "uncapturable patch") in res.excluded
        assert {r.id for r in res.ranking} == {"a", "c"}
        assert res.winner == "a"

    def test_missing_pair_defaults_to_coin_flip(self) -> None:
        # No pairwise data at all: all worst_case = expected = 0.5, id tie-break.
        res = select_best(_cands("b", "a", "c"), {})
        assert res.winner == "a"
        assert all(abs(r.expected - 0.5) < 1e-9 for r in res.ranking)

    def test_mirror_probability_derived(self) -> None:
        # Only (a,b) given; (b,a) must be derived as 1 - P.
        pw = {("a", "b"): 0.9}
        res = select_best(_cands("a", "b"), pw)
        wc = {r.id: r.worst_case for r in res.ranking}
        assert abs(wc["a"] - 0.9) < 1e-9
        assert abs(wc["b"] - 0.1) < 1e-9
        assert res.winner == "a"

    def test_ranking_is_ordered_and_ranked(self) -> None:
        pw = {("a", "b"): 0.9, ("a", "c"): 0.9, ("b", "c"): 0.9}
        res = select_best(_cands("a", "b", "c"), pw)
        assert [r.rank for r in res.ranking] == [1, 2, 3]
        assert [r.id for r in res.ranking] == ["a", "b", "c"]
