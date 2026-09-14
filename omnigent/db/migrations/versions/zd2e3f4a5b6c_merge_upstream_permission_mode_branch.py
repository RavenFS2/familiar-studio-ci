"""merge the upstream scheduled_tasks.permission_mode branch into the fork chain

Revision ID: zd2e3f4a5b6c
Revises: zc1d2e3f4a5b, e5d9bc8ac650
Create Date: 2026-08-31 00:00:00.000000

The 2026-08-31 upstream forward-merge brought ``e5d9bc8ac650`` (upstream,
branching from ``za1b2c3d4e5f``) while the fork chain had continued through
``zb1c2d3e4f5a`` and ``zc1d2e3f4a5b``. Two heads make every ``upgrade head``
fail, so this no-op merge revision joins them; databases already stamped on
either branch apply the missing side and land here.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "zd2e3f4a5b6c"
down_revision: str | Sequence[str] | None = ("zc1d2e3f4a5b", "e5d9bc8ac650")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No-op: both parent branches carry their own schema changes."""


def downgrade() -> None:
    """No-op: splitting back into the two parent heads needs no schema change."""
