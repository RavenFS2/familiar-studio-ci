from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine


def test_cloud_workflow_migration_creates_scoped_tables_and_indexes(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    inspector = sa.inspect(engine)
    assert {
        "cloud_workflow_provider_slots",
        "cloud_workflow_tasks",
        "cloud_workflow_events",
        "cloud_workflow_artifacts",
    }.issubset(inspector.get_table_names())
    assert inspector.get_pk_constraint("cloud_workflow_tasks")["constrained_columns"] == [
        "workspace_id",
        "id",
    ]
    assert inspector.get_foreign_keys("cloud_workflow_tasks") == []
    assert {item["name"] for item in inspector.get_indexes("cloud_workflow_tasks")} == {
        "ix_cloud_workflow_tasks_owner",
        "ix_cloud_workflow_tasks_refresh",
    }
    columns = {item["name"] for item in inspector.get_columns("cloud_workflow_tasks")}
    assert {
        "project_id",
        "user_id",
        "provider",
        "source_id",
        "starting_branch",
        "base_sha",
        "state",
        "safe_error_code",
        "create_attempted_at",
        "refresh_lease_owner",
        "refresh_lease_expires_at",
        "event_cursor",
    }.issubset(columns)
    assert not any("secret" in column for column in columns)


def test_cloud_workflow_migration_downgrade_and_reupgrade(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "za1b2c3d4e5f")
    assert "cloud_workflow_tasks" not in sa.inspect(engine).get_table_names()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    assert "cloud_workflow_tasks" in sa.inspect(engine).get_table_names()
    engine.dispose()
    clear_engine_cache()
