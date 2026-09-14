"""add tasks and task acceptance checks (FS-TASK-ENTITY-01)

Revision ID: zg5a6b7c8d9e
Revises: zf4a5b6c7d8e
Create Date: 2026-09-03 00:00:00.000000

Reintroduces a task concept that upstream dropped in ``b9c1d2e3f4a5``
because nothing ever populated it. The difference is not the schema: a
task here cannot exist without a declared acceptance criterion, cannot
be closed without a reason, and cannot reach ``succeeded`` without a row
in ``task_acceptance_checks`` that passed on the current attempt. The
rules live in ``omnigent.orchestration.task_acceptance`` and are applied
by ``TaskStore`` inside the transaction that writes ``state``.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16

revision: str = "zg5a6b7c8d9e"
down_revision: str | None = "zf4a5b6c7d8e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tasks",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("goal", CompressedText(), nullable=False),
        sa.Column("acceptance_kind", sa.String(32), nullable=False),
        sa.Column("acceptance_spec", CompressedText(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("conversation_id", Uuid16(), nullable=True),
        sa.Column("parent_task_id", Uuid16(), nullable=True),
        sa.Column("terminal_reason", sa.String(256), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.Column("closed_at", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index("ix_tasks_state", "tasks", ["workspace_id", "state", "created_at", "id"])
    op.create_index("ix_tasks_conversation_id", "tasks", ["workspace_id", "conversation_id", "id"])
    op.create_index("ix_tasks_parent_task_id", "tasks", ["workspace_id", "parent_task_id", "id"])

    op.create_table(
        "task_acceptance_checks",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("task_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("provenance", sa.String(32), nullable=False),
        sa.Column("detail", CompressedText(), nullable=False),
        sa.Column("evidence", CompressedText(), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "task_id", "id"),
        sa.UniqueConstraint("workspace_id", "task_id", "seq", name="uq_task_acceptance_check_seq"),
    )
    op.create_index(
        "ix_task_acceptance_checks_lookup",
        "task_acceptance_checks",
        ["workspace_id", "task_id", "outcome", "attempt", "seq"],
    )


def downgrade() -> None:
    op.drop_index("ix_task_acceptance_checks_lookup", table_name="task_acceptance_checks")
    op.drop_table("task_acceptance_checks")
    op.drop_index("ix_tasks_parent_task_id", table_name="tasks")
    op.drop_index("ix_tasks_conversation_id", table_name="tasks")
    op.drop_index("ix_tasks_state", table_name="tasks")
    op.drop_table("tasks")
