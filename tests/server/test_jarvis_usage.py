"""Recorded project spend must state coverage, not silently price missing workers at zero."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.server.jarvis_usage import project_usage


def row(sid, parent, cost=None):
    return SimpleNamespace(
        id=sid,
        parent_conversation_id=parent,
        root_conversation_id="root",
        session_usage={} if cost is None else {"total_cost_usd": cost},
    )


def store_for(rows):
    store = Mock()
    store.get_conversation.side_effect = lambda sid: next(r for r in rows if r.id == sid)
    store.list_conversations.return_value = SimpleNamespace(
        data=rows,
        has_more=False,
        last_id=None,
    )
    return store


def test_subtree_coverage_includes_children_once_and_excludes_siblings():
    rows = [
        row("root", None, 100),
        row("project", "root", 2),
        row("child", "project", 3),
        row("missing", "child"),
        row("sibling", "root", 900),
    ]
    result = project_usage(store_for(rows), "project")
    assert result["recorded_cost_usd"] == 5
    assert result["sessions_total"] == 3
    assert result["sessions_priced"] == 2
    assert result["sessions_unpriced"] == 1
    assert result["all_sessions_priced"] is False
    assert result["scope"] == "project_subtree_excluding_jarvis_manager"


@pytest.mark.parametrize("cost", [None, True, -1, float("nan"), float("inf"), "1"])
def test_absent_or_invalid_cost_is_unknown(cost):
    result = project_usage(store_for([row("root", None, cost)]), "root")
    assert result["recorded_cost_usd"] is None
    assert result["sessions_priced"] == 0
    assert result["sessions_unpriced"] == 1


def test_explicit_zero_is_priced():
    result = project_usage(store_for([row("root", None, 0)]), "root")
    assert result["recorded_cost_usd"] == 0
    assert result["all_sessions_priced"] is True


def test_paged_tree_is_not_an_atomic_observation():
    rows = [row("root", None, 1), row("child", "root", 2)]
    store = store_for(rows)
    store.list_conversations.side_effect = [
        SimpleNamespace(data=rows[:1], has_more=True, last_id="root"),
        SimpleNamespace(data=rows[1:], has_more=False, last_id="child"),
    ]
    result = project_usage(store, "root")
    assert result["recorded_cost_usd"] == 3
    assert result["tree_read_paged"] is True


def test_missing_project_has_no_complete_coverage():
    store = Mock()
    store.get_conversation.return_value = None
    result = project_usage(store, "gone")
    assert result["sessions_total"] == 0
    assert result["all_sessions_priced"] is False
    assert result["recorded_cost_usd"] is None
