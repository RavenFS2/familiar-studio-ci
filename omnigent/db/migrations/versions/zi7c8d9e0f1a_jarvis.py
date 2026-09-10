"""Add durable Jarvis profiles and event admission.

Revision ID: zi7c8d9e0f1a
Revises: zh6b7c8d9e0f
"""

import sqlalchemy as sa
from alembic import op

revision = "zi7c8d9e0f1a"
down_revision = "zh6b7c8d9e0f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create isolated profiles and indexed durable event queue."""
    op.create_table(
        "jarvis_profiles",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id"),
    )
    op.create_table(
        "jarvis_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("project_session_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("next_attempt_at", sa.Float(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_jarvis_events_owner", "jarvis_events", ["workspace_id", "owner_id", "status"]
    )


def downgrade() -> None:
    """Remove only Jarvis tables."""
    op.drop_table("jarvis_events")
    op.drop_table("jarvis_profiles")
