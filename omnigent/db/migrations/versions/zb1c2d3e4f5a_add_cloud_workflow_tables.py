"""add durable cloud workflow tables

Revision ID: zb1c2d3e4f5a
Revises: za1b2c3d4e5f
Create Date: 2026-08-26 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16

revision: str = "zb1c2d3e4f5a"
down_revision: str | None = "za1b2c3d4e5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "cloud_workflow_provider_slots",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("task_id", Uuid16(), nullable=False),
        sa.Column("acquired_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "provider"),
    )
    op.create_table(
        "cloud_workflow_tasks",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("source_id", sa.String(512), nullable=False),
        sa.Column("starting_branch", sa.String(255), nullable=False),
        sa.Column("base_sha", sa.String(64), nullable=True),
        sa.Column("prompt", CompressedText(), nullable=False),
        sa.Column("title", sa.String(256), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("provider_task_id", sa.String(256), nullable=True),
        sa.Column("web_url", sa.String(2048), nullable=True),
        sa.Column("safe_error_code", sa.String(64), nullable=True),
        sa.Column("safe_error", sa.String(512), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("create_attempted_at", sa.Integer(), nullable=True),
        sa.Column("provider_created_at", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.Integer(), nullable=True),
        sa.Column("terminal_at", sa.Integer(), nullable=True),
        sa.Column("next_refresh_at", sa.Integer(), nullable=True),
        sa.Column("refresh_lease_owner", sa.String(128), nullable=True),
        sa.Column("refresh_lease_expires_at", sa.Integer(), nullable=True),
        sa.Column("event_cursor", sa.String(512), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id", "provider", "provider_task_id", name="uq_cloud_workflow_provider_task"
        ),
    )
    op.create_index(
        "ix_cloud_workflow_tasks_owner",
        "cloud_workflow_tasks",
        ["workspace_id", "project_id", "user_id", "created_at", "id"],
    )
    op.create_index(
        "ix_cloud_workflow_tasks_refresh",
        "cloud_workflow_tasks",
        ["workspace_id", "state", "next_refresh_at", "id"],
    )
    op.create_table(
        "cloud_workflow_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("task_id", Uuid16(), nullable=False),
        sa.Column("provider_event_id", sa.String(512), nullable=False),
        sa.Column("occurred_at", sa.Integer(), nullable=False),
        sa.Column("originator", sa.String(64), nullable=False),
        sa.Column("description", CompressedText(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id", "task_id", "provider_event_id", name="uq_cloud_workflow_event"
        ),
    )
    op.create_index(
        "ix_cloud_workflow_events_task",
        "cloud_workflow_events",
        ["workspace_id", "task_id", "occurred_at", "id"],
    )
    op.create_table(
        "cloud_workflow_artifacts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("task_id", Uuid16(), nullable=False),
        sa.Column("event_id", Uuid16(), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("media_type", sa.String(128), nullable=False),
        sa.Column("base_commit", sa.String(64), nullable=True),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("content", CompressedText(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.UniqueConstraint(
            "workspace_id", "task_id", "checksum", name="uq_cloud_workflow_artifact"
        ),
    )
    op.create_index(
        "ix_cloud_workflow_artifacts_task",
        "cloud_workflow_artifacts",
        ["workspace_id", "task_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_cloud_workflow_artifacts_task", table_name="cloud_workflow_artifacts")
    op.drop_table("cloud_workflow_artifacts")
    op.drop_index("ix_cloud_workflow_events_task", table_name="cloud_workflow_events")
    op.drop_table("cloud_workflow_events")
    op.drop_index("ix_cloud_workflow_tasks_refresh", table_name="cloud_workflow_tasks")
    op.drop_index("ix_cloud_workflow_tasks_owner", table_name="cloud_workflow_tasks")
    op.drop_table("cloud_workflow_tasks")
    op.drop_table("cloud_workflow_provider_slots")
