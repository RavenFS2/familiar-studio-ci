"""add append-only delivery receipts table (FS-OMNI-11)

Revision ID: zc1d2e3f4a5b
Revises: zb1c2d3e4f5a
Create Date: 2026-08-31 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16

revision: str = "zc1d2e3f4a5b"
down_revision: str | None = "zb1c2d3e4f5a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "delivery_receipts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("parent_conversation_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("implementer_conversation_id", Uuid16(), nullable=False),
        sa.Column("reviewer_conversation_id", Uuid16(), nullable=False),
        sa.Column("implementer_agent", sa.String(255), nullable=True),
        sa.Column("reviewer_agent", sa.String(255), nullable=True),
        sa.Column("implementer_model", sa.String(256), nullable=True),
        sa.Column("reviewer_model", sa.String(256), nullable=True),
        sa.Column("implementer_provider", sa.String(64), nullable=True),
        sa.Column("reviewer_provider", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("reason_codes", CompressedText(), nullable=False),
        sa.Column("candidate_digest", sa.String(64), nullable=False),
        sa.Column("reviewed_candidate_digest", sa.String(64), nullable=False),
        sa.Column("reviewed_target_digest", sa.String(64), nullable=False),
        sa.Column("current_target_digest", sa.String(64), nullable=False),
        sa.Column("verdict", sa.String(64), nullable=False),
        sa.Column("artifacts", CompressedText(), nullable=False),
        sa.Column("self_check_evidence", CompressedText(), nullable=False),
        sa.Column("review_evidence", CompressedText(), nullable=False),
        sa.Column("pre_tree_digest", sa.String(64), nullable=False),
        sa.Column("post_tree_digest", sa.String(64), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "parent_conversation_id", "id"),
        sa.UniqueConstraint(
            "workspace_id", "request_fingerprint", name="uq_delivery_receipt_request"
        ),
    )


def downgrade() -> None:
    op.drop_table("delivery_receipts")
