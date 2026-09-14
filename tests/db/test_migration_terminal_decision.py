"""Historical semantics for the scheduled-task terminal-decision migration."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_BASE_REVISION = "ze3f4a5b6c7d"
_HEAD_REVISION = "zf4a5b6c7d8e"
_RUN_COLUMNS = {
    "completion_contract",
    "task_contract_version",
    "transport_outcome",
    "transport_error",
    "transport_error_code",
    "task_decision",
    "decision_reason_codes",
    "delivery_receipt_id",
    "delivery_request_fingerprint",
    "decision_fingerprint",
}
_DECISION_COLUMNS = _RUN_COLUMNS - {"completion_contract", "task_contract_version"}


def _columns(engine: sa.Engine, table: str) -> dict[str, dict[str, object]]:
    """Return reflected column metadata keyed by column name."""
    return {column["name"]: column for column in sa.inspect(engine).get_columns(table)}


def test_terminal_decision_migration_preserves_historical_semantics(
    tmp_path: Path,
) -> None:
    """Running rows get the sentinel; terminal rows and decisions stay unknown."""
    uri = f"sqlite:///{tmp_path / 'terminal-decision-roundtrip.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    terminal_run_id = bytes.fromhex("00" * 15 + "11")
    running_run_id = bytes.fromhex("00" * 15 + "12")
    task_id = bytes.fromhex("00" * 15 + "21")
    agent_id = bytes.fromhex("00" * 15 + "31")

    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _BASE_REVISION)

        before_task_columns = set(_columns(engine, "scheduled_tasks"))
        before_run_columns = set(_columns(engine, "scheduled_task_runs"))
        assert "completion_contract" not in before_task_columns
        assert not (_RUN_COLUMNS & before_run_columns)

        metadata = sa.MetaData()
        tasks = sa.Table("scheduled_tasks", metadata, autoload_with=engine)
        runs = sa.Table("scheduled_task_runs", metadata, autoload_with=engine)
        with engine.begin() as connection:
            connection.execute(
                tasks.insert().values(
                    workspace_id=0,
                    id=task_id,
                    name="historical",
                    prompt=b"historical prompt",
                    rrule="FREQ=MINUTELY",
                    user_id="legacy-user",
                    agent_id=agent_id,
                    timezone="UTC",
                    state=1,
                    created_at=1,
                )
            )
            connection.execute(
                runs.insert(),
                [
                    {
                        "workspace_id": 0,
                        "id": terminal_run_id,
                        "scheduled_task_id": task_id,
                        "status": 3,
                        "scheduled_at": 10,
                        "fired_at": None,
                        "finished_at": 11,
                    },
                    {
                        "workspace_id": 0,
                        "id": running_run_id,
                        "scheduled_task_id": task_id,
                        "status": 2,
                        "scheduled_at": 20,
                        "fired_at": 21,
                        "finished_at": None,
                    },
                ],
            )

        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, _HEAD_REVISION)

        task_columns = _columns(engine, "scheduled_tasks")
        run_columns = _columns(engine, "scheduled_task_runs")
        assert set(task_columns) == before_task_columns | {"completion_contract"}
        assert set(run_columns) == before_run_columns | _RUN_COLUMNS
        assert task_columns["completion_contract"]["nullable"] is False
        assert "transport.v1" in str(task_columns["completion_contract"]["default"])

        with engine.connect() as connection:
            assert (
                connection.execute(
                    sa.text("SELECT completion_contract FROM scheduled_tasks")
                ).scalar_one()
                == "transport.v1"
            )
            rows = (
                connection.execute(
                    sa.text(
                        "SELECT status, completion_contract, task_contract_version, "
                        "transport_outcome, transport_error, transport_error_code, "
                        "task_decision, decision_reason_codes, delivery_receipt_id, "
                        "delivery_request_fingerprint, decision_fingerprint "
                        "FROM scheduled_task_runs ORDER BY status"
                    )
                )
                .mappings()
                .all()
            )

        running, terminal = rows
        assert running["status"] == 2
        assert running["completion_contract"] == "transport.v1"
        assert running["task_contract_version"] == "legacy-unversioned.v1"
        assert terminal["status"] == 3
        assert terminal["completion_contract"] == "transport.v1"
        assert terminal["task_contract_version"] is None
        assert all(running[column] is None for column in _DECISION_COLUMNS)
        assert all(terminal[column] is None for column in _DECISION_COLUMNS)

        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _BASE_REVISION)

        assert set(_columns(engine, "scheduled_tasks")) == before_task_columns
        assert set(_columns(engine, "scheduled_task_runs")) == before_run_columns
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT status FROM scheduled_task_runs ORDER BY status")
            ).scalars().all() == [2, 3]

        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, _HEAD_REVISION)

        assert set(_columns(engine, "scheduled_tasks")) == (
            before_task_columns | {"completion_contract"}
        )
        assert set(_columns(engine, "scheduled_task_runs")) == (before_run_columns | _RUN_COLUMNS)
    finally:
        engine.dispose()
        clear_engine_cache()
