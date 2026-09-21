"""The metric read path against a real store (FS-TASK-METRIC-03).

The pure report is tested next door. What matters here is that the store
actually resolves *which* check closed a task — a success is credited to
the tier of the passing check on the attempt that closed it, not to any
passing check the task ever had — and that the CLI reads without writing.
"""

from __future__ import annotations

import json

import pytest

from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_MANUAL,
    CHECK_FAILED,
    CHECK_PASSED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    SUCCEEDED,
)
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from omnigent.task_metrics.__main__ import main, read_only_uri
from omnigent.task_metrics.report import build_report

_COMMAND = {"command": "pytest -q", "expected_exit_code": 0}


@pytest.fixture()
def task_store(db_uri: str) -> SqlAlchemyTaskStore:
    """
    :returns: A SqlAlchemyTaskStore backed by the test database.
    """
    return SqlAlchemyTaskStore(db_uri)


def _run(
    store: SqlAlchemyTaskStore,
    *,
    provenance: str = PROVENANCE_PLATFORM_OBSERVED,
    kind: str = ACCEPTANCE_COMMAND,
    spec: dict | None = None,
    created_at: int = 1_000,
    close: bool = True,
) -> str:
    """Declare, start, check and (optionally) close one task.

    :param store: The store under test.
    :param provenance: Tier for the passing check.
    :param kind: Acceptance kind.
    :param spec: Acceptance spec, defaulting to a command criterion.
    :param created_at: Declaration timestamp.
    :param close: Whether to close the task as succeeded.
    :returns: The task id.
    """
    task_id = store.create(
        goal="Work",
        acceptance_kind=kind,
        acceptance_spec=spec if spec is not None else _COMMAND,
        now=created_at,
    ).id
    store.transition(task_id, READY, now=created_at)
    store.transition(task_id, RUNNING, now=created_at)
    store.record_check(task_id, outcome=CHECK_PASSED, provenance=provenance, now=created_at)
    if close:
        store.transition(task_id, SUCCEEDED, terminal_reason="done", now=created_at)
    return task_id


def test_a_success_is_credited_to_the_tier_that_closed_it(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """Each closing tier is read from the check on the closing attempt."""
    _run(task_store, provenance=PROVENANCE_PLATFORM_OBSERVED)
    _run(task_store, provenance=PROVENANCE_AGENT_REPORTED)
    _run(
        task_store,
        provenance=PROVENANCE_HUMAN_ATTESTED,
        kind=ACCEPTANCE_MANUAL,
        spec={"instructions": "Look at it"},
    )

    report = build_report(task_store.outcomes())
    assert report.closed_by_state == {SUCCEEDED: 3}
    assert report.succeeded_by_provenance == {
        PROVENANCE_AGENT_REPORTED: 1,
        PROVENANCE_HUMAN_ATTESTED: 1,
        PROVENANCE_PLATFORM_OBSERVED: 1,
    }
    assert report.verified_successes == 2
    assert report.asserted_successes == 1
    assert report.manual_closed == 1
    assert report.machine_checkable_closed == 2


def test_a_pass_from_an_earlier_attempt_does_not_credit_the_success(
    task_store: SqlAlchemyTaskStore,
) -> None:
    """The closing tier is the one on the attempt that actually closed it."""
    task_id = task_store.create(
        goal="Retry me",
        acceptance_kind=ACCEPTANCE_COMMAND,
        acceptance_spec=_COMMAND,
        max_attempts=2,
    ).id
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    # Attempt 1 passed at the strongest tier, then the task went round again.
    task_store.record_check(task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_PLATFORM_OBSERVED)
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    task_store.record_check(task_id, outcome=CHECK_PASSED, provenance=PROVENANCE_AGENT_REPORTED)
    task_store.transition(task_id, SUCCEEDED, terminal_reason="closed on attempt 2")

    report = build_report(task_store.outcomes())
    assert report.succeeded_by_provenance == {PROVENANCE_AGENT_REPORTED: 1}
    assert report.verified_successes == 0


def test_failed_checks_do_not_credit_anything(task_store: SqlAlchemyTaskStore) -> None:
    """Only passing checks are consulted for the closing tier."""
    task_id = task_store.create(
        goal="Nope", acceptance_kind=ACCEPTANCE_COMMAND, acceptance_spec=_COMMAND
    ).id
    task_store.transition(task_id, READY)
    task_store.transition(task_id, RUNNING)
    task_store.record_check(task_id, outcome=CHECK_FAILED, provenance=PROVENANCE_PLATFORM_OBSERVED)
    task_store.transition(task_id, "failed", terminal_reason="criterion not met")

    report = build_report(task_store.outcomes())
    assert report.succeeded_by_provenance == {}
    assert report.closed_by_state == {"failed": 1}


def test_the_window_bounds_what_is_counted(task_store: SqlAlchemyTaskStore) -> None:
    """A metric over the wrong window is a wrong metric."""
    _run(task_store, created_at=1_000)
    _run(task_store, created_at=5_000)
    assert build_report(task_store.outcomes(since=4_000)).declared == 1
    assert build_report(task_store.outcomes(until=4_000)).declared == 1
    assert build_report(task_store.outcomes()).declared == 2


def test_open_tasks_appear_without_a_closing_tier(task_store: SqlAlchemyTaskStore) -> None:
    """A running task is counted as open, not as an unverified success."""
    _run(task_store, close=False)
    report = build_report(task_store.outcomes())
    assert report.open_by_state == {RUNNING: 1}
    assert report.closed == 0
    assert report.completion_rate is None


class TestCli:
    def test_text_output_names_both_rates(
        self, db_uri: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """
        :param db_uri: Test database URI.
        :param capsys: Pytest capture fixture.
        """
        _run(SqlAlchemyTaskStore(db_uri), provenance=PROVENANCE_AGENT_REPORTED)
        assert main(["--database-uri", db_uri]) == 0
        out = capsys.readouterr().out
        assert "completion    100.0%" in out
        assert "verified      0.0%" in out

    def test_json_output_is_parseable(
        self, db_uri: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """
        :param db_uri: Test database URI.
        :param capsys: Pytest capture fixture.
        """
        _run(SqlAlchemyTaskStore(db_uri), provenance=PROVENANCE_PLATFORM_OBSERVED)
        assert main(["--database-uri", db_uri, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["verified_successes"] == 1
        assert payload["verified_rate"] == 1.0

    def test_fail_if_unverified_gates_on_self_reported_successes(
        self, db_uri: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The gate for a completion claim that is supposed to mean something.

        :param db_uri: Test database URI.
        :param capsys: Pytest capture fixture.
        """
        store = SqlAlchemyTaskStore(db_uri)
        _run(store, provenance=PROVENANCE_PLATFORM_OBSERVED)
        assert main(["--database-uri", db_uri, "--fail-if-unverified"]) == 0
        _run(store, provenance=PROVENANCE_AGENT_REPORTED)
        assert main(["--database-uri", db_uri, "--fail-if-unverified"]) == 1
        capsys.readouterr()

    def test_a_nonsensical_window_is_refused(
        self, db_uri: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """
        :param db_uri: Test database URI.
        :param capsys: Pytest capture fixture.
        """
        assert main(["--database-uri", db_uri, "--days", "0"]) == 2
        assert main(["--database-uri", db_uri, "--limit", "0"]) == 2
        capsys.readouterr()

    def test_reading_the_metric_writes_nothing(self, db_uri: str, tmp_path) -> None:
        """Pointing this at a live database must be safe.

        :param db_uri: Test database URI.
        :param tmp_path: Pytest temporary directory fixture.
        """
        from pathlib import Path

        _run(SqlAlchemyTaskStore(db_uri))
        db_path = Path(db_uri.removeprefix("sqlite:///"))
        before = db_path.stat().st_mtime_ns, db_path.stat().st_size
        assert main(["--database-uri", db_uri, "--json"]) == 0
        after = db_path.stat().st_mtime_ns, db_path.stat().st_size
        assert before == after

    def test_a_schema_without_task_tables_is_refused_not_migrated(
        self, tmp_path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The defect this test exists for: measuring is not permission to migrate.

        The shared engine factory runs Alembic to head on first open. A
        metric pointed at a live database still served by the previous
        build would have upgraded it silently.

        :param tmp_path: Pytest temporary directory fixture.
        :param capsys: Pytest capture fixture.
        """
        from pathlib import Path

        import sqlalchemy as sa
        from alembic import command

        from omnigent.db.utils import (
            _build_alembic_config,
            clear_engine_cache,
            get_or_create_engine,
        )

        uri = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
        engine = get_or_create_engine(uri)
        config = _build_alembic_config(uri)
        try:
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.downgrade(config, "zf4a5b6c7d8e")
            assert "tasks" not in set(sa.inspect(engine).get_table_names())
        finally:
            engine.dispose()
            clear_engine_cache()

        db_path = Path(uri.removeprefix("sqlite:///"))
        before = db_path.read_bytes()
        assert main(["--database-uri", uri]) == 2
        assert db_path.read_bytes() == before
        assert "no tasks table" in capsys.readouterr().err

    def test_an_unreadable_database_is_reported_not_raised(
        self, tmp_path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A driver failure is unusable input, not a traceback.

        :param tmp_path: Pytest temporary directory fixture.
        :param capsys: Pytest capture fixture.
        """
        broken = tmp_path / "not-a-db.sqlite"
        broken.write_bytes(b"this is not a database")
        assert main(["--database-uri", f"sqlite:///{broken.as_posix()}"]) == 2
        assert "cannot read" in capsys.readouterr().err


class TestReadOnlyUri:
    def test_sqlite_paths_are_rewritten_for_read_only_open(self) -> None:
        """Connecting read-write is what checkpoints a WAL file."""
        assert read_only_uri("sqlite:///C:/x/y.db") == (
            "sqlite:///file:C:/x/y.db?mode=ro&uri=true"
        )

    def test_windows_separators_and_spaces_survive(self) -> None:
        """A URI filename takes forward slashes and percent-encoding."""
        windows_uri = "sqlite:///C:" + chr(92) + "Users" + chr(92) + "a b" + chr(92) + "t.db"
        assert read_only_uri(windows_uri) == "sqlite:///file:C:/Users/a%20b/t.db?mode=ro&uri=true"

    def test_other_dialects_and_memory_are_left_alone(self) -> None:
        """Only SQLite writes on connect; the rest just take SELECTs."""
        assert read_only_uri("postgresql://u:p@h/db") == "postgresql://u:p@h/db"
        assert read_only_uri("sqlite:///:memory:") == "sqlite:///:memory:"
        assert read_only_uri("sqlite:///file:x.db?mode=rw&uri=true") == (
            "sqlite:///file:x.db?mode=rw&uri=true"
        )

    def test_a_query_string_is_refused_rather_than_merged(self) -> None:
        """Guessing at SQLite's URI namespace could change semantics silently."""
        assert read_only_uri("sqlite:///x.db?foo=1") is None

    def test_a_wal_database_is_read_without_checkpointing_it(self, tmp_path) -> None:
        """The defect this exists for: connecting must not fold the WAL in.

        Opening a WAL-mode SQLite file read-write checkpoints the log into
        the main database and removes the ``-wal`` — a real modification,
        performed merely by connecting, to a file a live server owns.

        :param tmp_path: Pytest temporary directory fixture.
        """
        import sqlite3
        from pathlib import Path

        from omnigent.db.utils import clear_engine_cache, get_or_create_engine

        uri = f"sqlite:///{(tmp_path / 'wal.db').as_posix()}"
        _run(SqlAlchemyTaskStore(uri))
        get_or_create_engine(uri).dispose()
        clear_engine_cache()

        path = Path(tmp_path / "wal.db")
        wal = path.with_name(path.name + "-wal")
        # Leave committed-but-un-checkpointed content behind, which is the
        # state a running server's database file is actually in. The
        # connection stays open: closing the last one checkpoints.
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("UPDATE tasks SET updated_at = updated_at + 1")
        connection.commit()
        assert wal.exists() and wal.stat().st_size > 0

        before = path.read_bytes(), wal.read_bytes()
        try:
            assert main(["--database-uri", uri, "--json"]) == 0
            assert (path.read_bytes(), wal.read_bytes()) == before
        finally:
            connection.close()
