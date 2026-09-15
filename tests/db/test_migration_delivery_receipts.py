"""Tests for the FS-OMNI-11 delivery receipts migration (zc1d2e3f4a5b)."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine


def test_delivery_receipts_migration_creates_append_only_table(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    inspector = sa.inspect(engine)
    assert "delivery_receipts" in inspector.get_table_names()
    assert inspector.get_pk_constraint("delivery_receipts")["constrained_columns"] == [
        "workspace_id",
        "parent_conversation_id",
        "id",
    ]
    assert inspector.get_foreign_keys("delivery_receipts") == []
    unique = inspector.get_unique_constraints("delivery_receipts")
    assert {"name": "uq_delivery_receipt_request"}.items() <= unique[0].items()
    assert unique[0]["column_names"] == ["workspace_id", "request_fingerprint"]

    columns = {item["name"] for item in inspector.get_columns("delivery_receipts")}
    assert {
        "implementer_conversation_id",
        "reviewer_conversation_id",
        "implementer_provider",
        "reviewer_provider",
        "outcome",
        "reason_codes",
        "candidate_digest",
        "reviewed_candidate_digest",
        "reviewed_target_digest",
        "current_target_digest",
        "verdict",
        "artifacts",
        "self_check_evidence",
        "review_evidence",
        "request_fingerprint",
        "created_at",
        "created_by",
    }.issubset(columns)
    assert not any("secret" in column for column in columns)


def test_delivery_receipts_migration_downgrade_and_reupgrade(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "zb1c2d3e4f5a")
    assert "delivery_receipts" not in sa.inspect(engine).get_table_names()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    assert "delivery_receipts" in sa.inspect(engine).get_table_names()
    engine.dispose()
    clear_engine_cache()
