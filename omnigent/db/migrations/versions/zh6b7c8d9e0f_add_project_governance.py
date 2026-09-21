"""Persist chat project governance and unique session membership.

Revision ID: zh6b7c8d9e0f
Revises: zg5a6b7c8d9e
"""

import sqlalchemy as sa
from alembic import op

revision = "zh6b7c8d9e0f"
down_revision = "zg5a6b7c8d9e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create authoritative state and membership tables in the existing DB."""
    op.create_table(
        "project_governance",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("root_session_id", sa.String(128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "root_session_id"),
    )
    op.create_table(
        "project_governance_sessions",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("session_id", sa.String(128), nullable=False),
        sa.Column("root_session_id", sa.String(128), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "session_id"),
    )
    op.create_index(
        "ix_project_governance_sessions_root",
        "project_governance_sessions",
        ["workspace_id", "root_session_id"],
    )


def downgrade() -> None:
    """Remove only the governance tables."""
    op.drop_table("project_governance_sessions")
    op.drop_table("project_governance")
