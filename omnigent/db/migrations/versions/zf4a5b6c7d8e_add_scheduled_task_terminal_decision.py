"""add scheduled-task terminal-decision persistence

Revision ID: zf4a5b6c7d8e
Revises: ze3f4a5b6c7d
Create Date: 2026-09-01 00:00:00.000000

Renamed on integration (2026-09-02): the branch was cut before the fork gained
the no-op merge revision ``ze3f4a5b6c7d`` and reused that id; this revision now
follows it so the chain keeps a single head.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText

revision: str = "zf4a5b6c7d8e"
down_revision: str | None = "ze3f4a5b6c7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the scheduled-task completion-contract snapshot."""
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        batch_op.add_column(
            sa.Column(
                "completion_contract",
                sa.String(length=32),
                nullable=False,
                server_default="transport.v1",
            )
        )
    with op.batch_alter_table("scheduled_task_runs") as batch_op:
        batch_op.add_column(
            sa.Column(
                "completion_contract",
                sa.String(length=32),
                nullable=False,
                server_default="transport.v1",
            )
        )
        batch_op.add_column(
            sa.Column("task_contract_version", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(sa.Column("transport_outcome", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("transport_error", CompressedText(), nullable=True))
        batch_op.add_column(sa.Column("transport_error_code", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("task_decision", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("decision_reason_codes", CompressedText(), nullable=True))
        batch_op.add_column(sa.Column("delivery_receipt_id", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("delivery_request_fingerprint", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(sa.Column("decision_fingerprint", sa.String(length=64), nullable=True))
    op.execute(
        sa.text(
            "UPDATE scheduled_task_runs "
            "SET task_contract_version = 'legacy-unversioned.v1' "
            "WHERE status = 2"
        )
    )


def downgrade() -> None:
    """Remove the scheduled-task completion-contract snapshot."""
    with op.batch_alter_table("scheduled_task_runs") as batch_op:
        batch_op.drop_column("decision_fingerprint")
        batch_op.drop_column("delivery_request_fingerprint")
        batch_op.drop_column("delivery_receipt_id")
        batch_op.drop_column("decision_reason_codes")
        batch_op.drop_column("task_decision")
        batch_op.drop_column("transport_error_code")
        batch_op.drop_column("transport_error")
        batch_op.drop_column("transport_outcome")
        batch_op.drop_column("task_contract_version")
        batch_op.drop_column("completion_contract")
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        batch_op.drop_column("completion_contract")
