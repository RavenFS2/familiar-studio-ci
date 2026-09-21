"""Fence worker admission and parent completion in the durable task transaction."""

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversation, SqlTask, current_workspace_id
from omnigent.orchestration.task_acceptance import TERMINAL_STATES
from omnigent.stores.task_store import TaskRefusal


def bind_task_transition(session: Session, row: SqlTask, target: str) -> str | None:
    parent_id = row.parent_task_id
    workspace = current_workspace_id()
    if target == "running":
        parent_session = session.scalar(
            select(SqlConversation.parent_conversation_id).where(
                SqlConversation.workspace_id == workspace,
                SqlConversation.id == row.conversation_id,
            )
        )
        if parent_session:
            candidates = select(SqlTask.id).where(
                SqlTask.workspace_id == workspace,
                SqlTask.conversation_id == parent_session,
                SqlTask.state == "running",
            )
            if parent_id is not None:
                candidates = candidates.where(SqlTask.id == parent_id)
            parents = list(session.scalars(candidates.limit(2)))
            if len(parents) != 1:
                raise TaskRefusal(
                    ("PARENT_TASK_REQUIRED",),
                    "A worker needs one active task in its parent session; "
                    "declare it before delegation",
                )
            parent_id = parents[0]
        if parent_id is not None:
            if parent_id == row.id:
                raise TaskRefusal(("PARENT_TASK_REQUIRED",), "A task cannot parent itself")
            locked = session.scalar(
                update(SqlTask)
                .where(
                    SqlTask.workspace_id == workspace,
                    SqlTask.id == parent_id,
                    SqlTask.state == "running",
                )
                .values(updated_at=SqlTask.updated_at)
                .returning(SqlTask.id)
            )
            if locked is None:
                raise TaskRefusal(
                    ("PARENT_TASK_REQUIRED",), "The parent task is no longer running"
                )
    if target == "succeeded":
        from omnigent.stores.adaptive_delivery import require_parent_acceptance

        require_parent_acceptance(session, row)
    if target in TERMINAL_STATES:
        # Serialize completion against admission, which locks this same parent row.
        session.execute(
            update(SqlTask)
            .where(
                SqlTask.workspace_id == workspace,
                SqlTask.id == row.id,
            )
            .values(updated_at=SqlTask.updated_at)
        )
        child = session.scalar(
            select(SqlTask.id)
            .where(
                SqlTask.workspace_id == workspace,
                SqlTask.parent_task_id == row.id,
                SqlTask.closed_at.is_(None),
            )
            .limit(1)
        )
        if child is not None:
            raise TaskRefusal(
                ("CHILD_TASKS_OPEN",),
                "Close child tasks before the parent enters a terminal state",
            )
    return parent_id
