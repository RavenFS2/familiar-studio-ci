"""Bounded coverage of recorded costs in an authorized project's spawn subtree."""

import math
from typing import Any

from omnigent.runtime.policies.builder import (
    _subtree_conversation_ids,
    load_verified_session_tree,
)
from omnigent.stores import ConversationStore


def project_usage(store: ConversationStore, session_id: str) -> dict[str, Any]:
    """Reuse the billing tree boundary; an absent price is not a free worker."""
    tree = load_verified_session_tree(session_id, store)
    ids = _subtree_conversation_ids(tree.rows, session_id)
    rows = {row.id: row for row in tree.rows if row.id in ids}
    costs = []
    for row in rows.values():
        cost = row.session_usage.get("total_cost_usd")
        if (
            isinstance(cost, (int, float))
            and not isinstance(cost, bool)
            and math.isfinite(cost)
            and cost >= 0
        ):
            costs.append(cost)
    return {
        "scope": "project_subtree_excluding_jarvis_manager",
        "recorded_cost_usd": sum(costs) if costs else None,
        "sessions_total": len(rows),
        "sessions_priced": len(costs),
        "sessions_unpriced": len(rows) - len(costs),
        "all_sessions_priced": bool(rows) and len(costs) == len(rows),
        "tree_read_paged": tree.paged,
        "detail": (
            "Recorded cumulative session cost, not a final provider invoice. "
            "Missing prices are unknown; in-flight usage may not yet be reported."
        ),
    }
