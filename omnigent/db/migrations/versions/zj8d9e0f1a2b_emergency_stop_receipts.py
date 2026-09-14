"""Persist private emergency-stop evidence.

Revision ID: zj8d9e0f1a2b
Revises: zi7c8d9e0f1a
"""

import sqlalchemy as sa
from alembic import op

revision = "zj8d9e0f1a2b"
down_revision = "zi7c8d9e0f1a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "emergency_stop_receipts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.String(128), nullable=False),
        sa.Column("runner_id", sa.String(128), nullable=True),
        sa.Column("host_id", sa.String(128), nullable=True),
        sa.Column("authority_id", sa.String(128), nullable=False),
        sa.Column("claim", sa.String(128), nullable=False),
        sa.Column("proof_version", sa.Integer(), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("execution_stopped", sa.Boolean(), nullable=False),
        sa.Column("boot_witness", sa.String(512), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "session_id"),
    )


def downgrade() -> None:
    op.drop_table("emergency_stop_receipts")
