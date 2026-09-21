"""Add durable project monitors and provider quota state.

Revision ID: zl0f1a2b3c4d
Revises: zk9e0f1a2b3c

Two tables in one revision, both keyed by ``workspace_id`` with no foreign
keys, in the style of the admission reservations migration:

* ``project_monitors`` — monitoring as a property of the project root, so a
  queue survives the loss or pause of the owner's Jarvis profile blob and a
  pause carries the reason it happened.
* ``provider_quota_state`` — a provider lane's limit state as durable rows,
  so a cooldown observed by one harness process is visible to route
  selection and queue failover in the server.
"""

import sqlalchemy as sa
from alembic import op

revision = "zl0f1a2b3c4d"
down_revision = "zk9e0f1a2b3c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_monitors",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("project_session_id", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(255), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("paused_reason", sa.String(64), nullable=True),
        sa.Column("last_tick_at", sa.Float(), nullable=True),
        sa.Column("last_outcome", sa.String(64), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_session_id"),
    )
    op.create_index("ix_project_monitors_enabled", "project_monitors", ["enabled", "workspace_id"])
    op.create_table(
        "provider_quota_state",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("provider_family", sa.String(128), nullable=False),
        sa.Column("account_key", sa.String(256), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("until_ts", sa.Float(), nullable=True),
        sa.Column("last_signal", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.CheckConstraint(
            "state IN ('ok', 'rate_limited', 'exhausted')",
            name="ck_provider_quota_state_state",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "provider_family", "account_key"),
    )


def downgrade() -> None:
    op.drop_table("provider_quota_state")
    op.drop_index("ix_project_monitors_enabled", table_name="project_monitors")
    op.drop_table("project_monitors")
