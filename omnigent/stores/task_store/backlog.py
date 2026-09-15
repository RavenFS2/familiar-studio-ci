"""All-time open-work metrics, independent of throughput pagination."""

from collections import Counter
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlTask, SqlTaskAcceptanceCheck, current_workspace_id
from omnigent.task_metrics.recovery import classify_recovery


def read_backlog(session: Session, *, now: int, stalled_after_s: int) -> dict[str, Any]:
    """Stream open tasks and their latest check in one workspace-scoped query."""
    from omnigent.stores.task_store.sqlalchemy_store import _check_to_entity, _task_to_entity

    latest = (
        select(func.max(SqlTaskAcceptanceCheck.seq))
        .where(
            SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
            SqlTaskAcceptanceCheck.task_id == SqlTask.id,
        )
        .correlate(SqlTask)
        .scalar_subquery()
    )
    stmt = (
        select(SqlTask, SqlTaskAcceptanceCheck)
        .outerjoin(
            SqlTaskAcceptanceCheck,
            and_(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == SqlTask.id,
                SqlTaskAcceptanceCheck.seq == latest,
            ),
        )
        .where(
            SqlTask.workspace_id == current_workspace_id(),
            SqlTask.state.in_(("draft", "ready", "running")),
        )
        .execution_options(yield_per=500)
    )
    stalled: Counter[str] = Counter()
    attention = 0
    oldest: int | None = None
    for row, check in session.execute(stmt):
        task = _task_to_entity(row)
        idle = max(0, now - task.updated_at)
        oldest = idle if oldest is None else max(oldest, idle)
        if idle >= stalled_after_s:
            stalled[task.state] += 1
        candidate = classify_recovery(
            task,
            [] if check is None else [_check_to_entity(check)],
            now=now,
            stalled_after_s=stalled_after_s,
        )
        attention += candidate.action == "attention_required"
    return {
        "backlog_scope": "all_time",
        "stalled_open": sum(stalled.values()),
        "stalled_by_state": dict(stalled),
        "oldest_open_idle_s": oldest,
        "attention_required": attention,
    }
