"""Tests for debate-review reconciliation (debate_review.py)."""

from __future__ import annotations

from omnigent.runtime.debate_review import (
    Finding,
    Refutation,
    ReviewStatus,
    reconcile,
)


def _f(reviewer: str, file: str, line: int, claim: str, conf: float, detail: str = "") -> Finding:
    return Finding(
        reviewer=reviewer, file=file, line=line, claim=claim, confidence=conf, detail=detail
    )


class TestReconcile:
    def test_single_finding_agreed(self) -> None:
        res = reconcile([_f("claude", "a.py", 10, "off-by-one", 0.9)])
        assert len(res.findings) == 1
        assert res.findings[0].status is ReviewStatus.AGREED
        assert res.agreed and not res.contested

    def test_two_reviewers_same_finding_deduped_and_agreed(self) -> None:
        res = reconcile(
            [
                _f("claude", "a.py", 10, "Off-by-one   error", 0.8),
                _f("codex", "a.py", 10, "off-by-one error", 0.9),  # same after normalise
            ]
        )
        assert len(res.findings) == 1
        f = res.findings[0]
        assert f.status is ReviewStatus.AGREED
        assert set(f.supporters) == {"claude", "codex"}
        assert abs(f.confidence - 0.9) < 1e-9  # max of the two

    def test_refutation_makes_contested(self) -> None:
        res = reconcile(
            [_f("claude", "a.py", 10, "unsafe deref", 0.9)],
            [Refutation("codex", "a.py", 10, "unsafe deref", "guarded on line 8")],
        )
        assert len(res.findings) == 1
        f = res.findings[0]
        assert f.status is ReviewStatus.CONTESTED
        assert f.refuters == ("codex",)
        assert res.contested and not res.agreed

    def test_below_threshold_dropped(self) -> None:
        res = reconcile(
            [
                _f("claude", "a.py", 10, "nit", 0.3),
                _f("claude", "b.py", 5, "real bug", 0.8),
            ],
            confidence_threshold=0.5,
        )
        assert [f.claim for f in res.findings] == ["real bug"]
        assert res.dropped_below_threshold == (("a.py", 10, "nit"),)

    def test_max_confidence_keeps_finding(self) -> None:
        # One low, one high on the SAME key -> max wins, kept.
        res = reconcile(
            [
                _f("claude", "a.py", 10, "bug", 0.3),
                _f("codex", "a.py", 10, "bug", 0.9),
            ],
            confidence_threshold=0.5,
        )
        assert len(res.findings) == 1
        assert res.dropped_below_threshold == ()

    def test_output_sorted_by_file_then_line(self) -> None:
        res = reconcile(
            [
                _f("claude", "b.py", 5, "x", 0.9),
                _f("claude", "a.py", 20, "y", 0.9),
                _f("claude", "a.py", 3, "z", 0.9),
            ]
        )
        assert [(f.file, f.line) for f in res.findings] == [("a.py", 3), ("a.py", 20), ("b.py", 5)]

    def test_details_collected(self) -> None:
        res = reconcile(
            [
                _f("claude", "a.py", 1, "bug", 0.9, detail="see line 1"),
                _f("codex", "a.py", 1, "bug", 0.9, detail="also here"),
            ]
        )
        assert set(res.findings[0].details) == {"see line 1", "also here"}

    def test_empty_input(self) -> None:
        res = reconcile([])
        assert res.findings == ()
        assert res.dropped_below_threshold == ()
