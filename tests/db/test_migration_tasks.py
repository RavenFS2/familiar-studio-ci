"""Tests for the FS-TASK-ENTITY-01 tasks migration (zg5a6b7c8d9e)."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_REVISION = "zg5a6b7c8d9e"
_BASE_REVISION = "zf4a5b6c7d8e"


def test_tasks_migration_creates_the_task_table(db_uri: str) -> None:
    """The task table exists with the key that lets a task outlive a session."""
    inspector = sa.inspect(get_or_create_engine(db_uri))
    assert "tasks" in inspector.get_table_names()
    # conversation_id is deliberately absent from the PK: a task is not
    # owned by the session that happens to be running it.
    assert inspector.get_pk_constraint("tasks")["constrained_columns"] == ["workspace_id", "id"]

    columns = {item["name"]: item for item in inspector.get_columns("tasks")}
    assert {
        "goal",
        "acceptance_kind",
        "acceptance_spec",
        "state",
        "attempts",
        "max_attempts",
        "conversation_id",
        "parent_task_id",
        "terminal_reason",
        "created_at",
        "updated_at",
        "closed_at",
        "created_by",
    } <= set(columns)
    assert columns["conversation_id"]["nullable"]
    assert columns["closed_at"]["nullable"]
    assert not columns["acceptance_kind"]["nullable"]
    assert not columns["state"]["nullable"]

    indexes = {item["name"] for item in inspector.get_indexes("tasks")}
    assert {"ix_tasks_state", "ix_tasks_conversation_id", "ix_tasks_parent_task_id"} <= indexes


def test_tasks_migration_creates_the_append_only_check_table(db_uri: str) -> None:
    """Checks are keyed per task so one task's evidence stays contiguous."""
    inspector = sa.inspect(get_or_create_engine(db_uri))
    assert "task_acceptance_checks" in inspector.get_table_names()
    assert inspector.get_pk_constraint("task_acceptance_checks")["constrained_columns"] == [
        "workspace_id",
        "task_id",
        "id",
    ]
    columns = {item["name"] for item in inspector.get_columns("task_acceptance_checks")}
    assert {
        "attempt",
        "kind",
        "outcome",
        "provenance",
        "detail",
        "evidence",
        "created_at",
        "created_by",
    } <= columns
    indexes = {item["name"] for item in inspector.get_indexes("task_acceptance_checks")}
    assert "ix_task_acceptance_checks_lookup" in indexes


def test_task_tables_carry_no_foreign_keys(db_uri: str) -> None:
    """Matching the rest of the schema, which dropped FKs in p1a2b3c4d5e6."""
    inspector = sa.inspect(get_or_create_engine(db_uri))
    assert inspector.get_foreign_keys("tasks") == []
    assert inspector.get_foreign_keys("task_acceptance_checks") == []


def test_downgrade_removes_both_tables_and_upgrade_restores_them(tmp_path: Path) -> None:
    """A migration whose downgrade was never run is a trap, not a rollback.

    :param tmp_path: Pytest temporary directory fixture.
    """
    uri = f"sqlite:///{tmp_path / 'tasks-roundtrip.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _BASE_REVISION)
        remaining = set(sa.inspect(engine).get_table_names())
        assert "tasks" not in remaining
        assert "task_acceptance_checks" not in remaining

        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, _REVISION)
        restored = set(sa.inspect(engine).get_table_names())
        assert {"tasks", "task_acceptance_checks"} <= restored
        indexes = {item["name"] for item in sa.inspect(engine).get_indexes("tasks")}
        assert "ix_tasks_state" in indexes
    finally:
        engine.dispose()
        clear_engine_cache()
