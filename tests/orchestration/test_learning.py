"""TeamAI-as-idea recall ranks tagged friction over unrelated notes."""

from __future__ import annotations

from omnigent.orchestration.learning import Learning, recall, validate_record


def test_validate_record_rejects_bad_kind() -> None:
    assert validate_record(kind="note", summary="x") == "invalid_kind"
    assert validate_record(kind="friction", summary="blast_radius denied git push") is None


def test_recall_prefers_matching_tags() -> None:
    items = (
        Learning(id="1", kind="win", summary="unrelated", tags=("ui",)),
        Learning(
            id="2",
            kind="friction",
            summary="do not close stage while validate is runnable",
            tags=("whocpa", "premature-close"),
        ),
    )
    hits = recall(items, "whocpa close")
    assert [h.id for h in hits] == ["2"]


def test_empty_query_returns_newest() -> None:
    items = [
        Learning(id=str(i), kind="win", summary=f"s{i}") for i in range(3)
    ]
    hits = recall(items, "", limit=2)
    assert [h.id for h in hits] == ["2", "1"]
