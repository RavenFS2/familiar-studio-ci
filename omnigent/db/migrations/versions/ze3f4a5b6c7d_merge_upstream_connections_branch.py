"""merge the upstream connections branch into the fork chain

Revision ID: ze3f4a5b6c7d
Revises: zd2e3f4a5b6c, ga1b2c3d4e5f
Create Date: 2026-09-01 00:00:00.000000

The 2026-09-01 upstream forward-merge brought ``ga1b2c3d4e5f`` (connections),
which branches from ``e5d9bc8ac650`` — the same upstream revision the previous
merge revision ``zd2e3f4a5b6c`` already joined from the fork side. Two heads
make every ``upgrade head`` fail, so this no-op merge revision joins them;
databases stamped on either branch apply the missing side and land here.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "ze3f4a5b6c7d"
down_revision: str | Sequence[str] | None = ("zd2e3f4a5b6c", "ga1b2c3d4e5f")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No-op: both parent branches carry their own schema changes."""


def downgrade() -> None:
    """No-op: splitting back into the two parent heads needs no schema change."""
