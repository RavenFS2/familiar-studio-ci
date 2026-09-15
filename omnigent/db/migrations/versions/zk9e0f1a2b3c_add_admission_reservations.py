"""Add durable global admission reservations.

Revision ID: zk9e0f1a2b3c
Revises: zj8d9e0f1a2b
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision = "zk9e0f1a2b3c"
down_revision = "zj8d9e0f1a2b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "hosts",
        sa.Column("max_concurrent_admissions", sa.Integer(), nullable=True),
    )
    op.create_table(
        "admission_reservations",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("actor_session_id", Uuid16(), nullable=False),
        sa.Column("child_session_id", Uuid16(), nullable=True),
        sa.Column("project_id", Uuid16(), nullable=True),
        sa.Column("runner_id", sa.String(128), nullable=True),
        sa.Column("host_id", Uuid16(), nullable=True),
        sa.Column("seat_id", sa.String(256), nullable=False),
        sa.Column("agent_name", sa.String(256), nullable=False),
        sa.Column("provider_family", sa.String(128), nullable=False),
        sa.Column("provider_account", sa.String(256), nullable=False),
        sa.Column("scope", sa.String(2048), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("lease_expires_at", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.Column("released_at", sa.Integer(), nullable=True),
        sa.Column("release_reason", sa.String(128), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'bound', 'released')",
            name="ck_admission_reservations_status",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_admission_reservations_active",
        "admission_reservations",
        ["workspace_id", "status", "lease_expires_at", "id"],
    )
    op.create_index(
        "ix_admission_reservations_child",
        "admission_reservations",
        ["workspace_id", "child_session_id", "status"],
    )
    op.create_index(
        "ix_admission_reservations_host_runner",
        "admission_reservations",
        ["workspace_id", "host_id", "runner_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_admission_reservations_host_runner", table_name="admission_reservations")
    op.drop_index("ix_admission_reservations_child", table_name="admission_reservations")
    op.drop_index("ix_admission_reservations_active", table_name="admission_reservations")
    op.drop_table("admission_reservations")
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.drop_column("max_concurrent_admissions")
