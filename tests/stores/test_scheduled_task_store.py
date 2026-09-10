"""Tests for :class:`SqlAlchemyScheduledTaskStore`.

Exercises ``create``, ``get``, ``list``, ``list_active``, ``update``,
``delete`` and the run methods (``create_run`` / ``list_runs``) against a real
SQLite database.
"""

from __future__ import annotations

import threading
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlScheduledTaskRun, workspace_scope
from omnigent.entities import ScheduledTaskRun
from omnigent.orchestration.terminal_decision import TerminalDecision
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


# scheduled_tasks.id / scheduled_task_runs.id / scheduled_task_id are Uuid16
# columns (16 raw bytes), read back as bare 32-char hex strings. ``_uid`` maps a
# readable seed to a deterministic bare-hex UUID so tests stay legible while the
# store still round-trips real UUIDs. agent_id / user_id / conversation_id
# stay plain strings — those columns are still ``String``.
def _uid(seed: str) -> str:
    """Deterministic bare 32-char hex UUID string from a short readable seed."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    """A fresh :class:`SqlAlchemyScheduledTaskStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyScheduledTaskStore` instance.
    """
    return SqlAlchemyScheduledTaskStore(db_uri)


# ── create / get ────────────────────────────────────────────────────────────


def test_create_returns_scheduled_task_with_all_fields(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``create`` echoes every field back, round-tripping the JSON columns."""
    task = store.create(
        scheduled_task_id=_uid("st_1"),
        name="nightly triage",
        prompt="Triage the inbox",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="alice@example.com",
        agent_id=_uid("ag_abc"),
        timezone="America/Los_Angeles",
        model_override="claude-opus-4-7",
        reasoning_effort="high",
        permission_mode="acceptEdits",
        workspace="/home/alice/repo",
        host_id=_uid("host_abc123"),
    )
    assert task.id == _uid("st_1")
    assert task.workspace_id == 0
    assert task.name == "nightly triage"
    assert task.prompt == "Triage the inbox"
    assert task.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    assert task.user_id == "alice@example.com"
    assert task.agent_id == _uid("ag_abc")
    assert task.timezone == "America/Los_Angeles"
    assert task.model_override == "claude-opus-4-7"
    assert task.reasoning_effort == "high"
    assert task.permission_mode == "acceptEdits"
    assert task.workspace == "/home/alice/repo"
    assert task.base_branch is None
    assert task.execution_target == "connected_host"
    assert task.host_id == _uid("host_abc123")
    assert task.state == "active"
    assert task.last_run_at is None
    assert task.last_run_conversation_id is None
    assert task.created_at > 0
    assert task.updated_at is None


def test_create_minimal_defaults(store: SqlAlchemyScheduledTaskStore) -> None:
    """Optional fields default sensibly (None overrides)."""
    task = store.create(
        scheduled_task_id=_uid("st_min"),
        name="minimal",
        prompt="do a thing",
        rrule="FREQ=MINUTELY",
        user_id="bob@example.com",
        agent_id=_uid("ag_min"),
        timezone="UTC",
    )
    assert task.model_override is None
    assert task.reasoning_effort is None
    assert task.permission_mode is None
    assert task.workspace is None
    assert task.base_branch is None
    assert task.execution_target == "connected_host"
    assert task.host_id is None
    assert task.state == "active"
    assert task.completion_contract == "transport.v1"


def test_create_completion_contract_round_trips(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task persists the selected completion contract for future firings."""
    created = store.create(
        scheduled_task_id=_uid("st_receipt_contract"),
        name="receipt governed",
        prompt="deliver with evidence",
        rrule="FREQ=MINUTELY",
        user_id="alice@example.com",
        agent_id=_uid("ag_receipt_contract"),
        timezone="UTC",
        completion_contract="delivery_receipt.v1",
    )

    assert created.completion_contract == "delivery_receipt.v1"
    reread = store.get(_uid("st_receipt_contract"))
    assert reread is not None
    assert reread.completion_contract == "delivery_receipt.v1"


def test_create_rejects_unknown_completion_contract(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Unknown completion contracts fail before a task row is inserted."""
    with pytest.raises(ValueError, match="unsupported completion contract"):
        store.create(
            scheduled_task_id=_uid("st_unknown_contract"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag_unknown_contract"),
            timezone="UTC",
            completion_contract="future.v2",
        )

    assert store.get(_uid("st_unknown_contract")) is None


# ── state enum ────────────────────────────────────────────────────────────────


def test_state_round_trips_as_string(store: SqlAlchemyScheduledTaskStore) -> None:
    """Every valid state name survives the string→int→string round trip.

    The entity exposes ``state`` as a string; the column stores an int code.
    """
    for i, name in enumerate(("active", "paused", "deleted")):
        task = store.create(
            scheduled_task_id=_uid(f"st_state_{i}"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state=name,
        )
        assert task.state == name
        assert isinstance(task.state, str)


def test_create_rejects_invalid_state(store: SqlAlchemyScheduledTaskStore) -> None:
    """An unknown state name is rejected by the codec (never reaches the DB)."""
    with pytest.raises(ValueError, match=r"scheduled_tasks\.state"):
        store.create(
            scheduled_task_id=_uid("st_badstate"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state="bogus",
        )


def test_update_host_id_reads_back(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating ``host_id`` reads the new value back."""
    store.create(
        scheduled_task_id=_uid("st_upd_host"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_upd_host"), host_id=_uid("host_xyz"))
    assert updated is not None
    assert updated.execution_target == "connected_host"
    assert updated.host_id == _uid("host_xyz")


def test_update_state_reads_back(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating ``state`` to ``paused`` reads back ``paused``."""
    store.create(
        scheduled_task_id=_uid("st_upd_state"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_upd_state"), state="paused")
    assert updated is not None
    assert updated.state == "paused"


def test_update_completion_contract_round_trips(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Changing a task contract affects the task's future firing snapshot."""
    store.create(
        scheduled_task_id=_uid("st_update_contract"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_update_contract"),
        timezone="UTC",
    )

    updated = store.update(_uid("st_update_contract"), completion_contract="delivery_receipt.v1")

    assert updated is not None
    assert updated.completion_contract == "delivery_receipt.v1"
    reread = store.get(_uid("st_update_contract"))
    assert reread is not None
    assert reread.completion_contract == "delivery_receipt.v1"


@pytest.mark.parametrize("value", [None, "future.v2"])
def test_update_rejects_invalid_completion_contract(
    store: SqlAlchemyScheduledTaskStore,
    value: str | None,
) -> None:
    """Explicit null and unknown contracts fail without changing the task."""
    task_id = _uid(f"st_invalid_update_contract_{value}")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_invalid_update_contract"),
        timezone="UTC",
    )

    with pytest.raises(ValueError, match="unsupported completion contract"):
        store.update(task_id, completion_contract=value)

    unchanged = store.get(task_id)
    assert unchanged is not None
    assert unchanged.completion_contract == "transport.v1"


def test_update_completion_contract_does_not_rewrite_past_run_snapshot(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Editing a task contract applies only to future run snapshots."""
    task_id = _uid("st_contract_future_only")
    run_id = _uid("sr_contract_past")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_contract_future_only"),
        timezone="UTC",
    )
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status="failed",
        scheduled_at=100,
    )

    updated = store.update(task_id, completion_contract="delivery_receipt.v1")

    assert updated is not None
    assert updated.completion_contract == "delivery_receipt.v1"
    historical = store.list_runs(task_id)[0][0]
    assert historical.id == run_id
    assert historical.completion_contract == "transport.v1"


# ── recurring trigger (rrule) ─────────────────────────────────────────────────


def test_create_recurring_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """A recurring task sets ``rrule``."""
    task = store.create(
        scheduled_task_id=_uid("st_recur"),
        name="recurring",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert task.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"


def test_update_changes_rrule(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating with a new ``rrule`` reschedules the recurring trigger."""
    store.create(
        scheduled_task_id=_uid("st_recron"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_recron"), rrule="FREQ=DAILY;BYHOUR=0;BYMINUTE=0")
    assert updated is not None
    assert updated.rrule == "FREQ=DAILY;BYHOUR=0;BYMINUTE=0"


def test_get_returns_created_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``get`` returns a previously created task."""
    store.create(
        scheduled_task_id=_uid("st_get"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_1"),
        timezone="UTC",
    )
    fetched = store.get(_uid("st_get"))
    assert fetched is not None
    assert fetched.id == _uid("st_get")


def test_get_missing_returns_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """``get`` returns ``None`` for an unknown id."""
    assert store.get(_uid("st_nope")) is None


# ── list / list_active ────────────────────────────────────────────────────────


def test_list_orders_by_created_at_then_id(store: SqlAlchemyScheduledTaskStore) -> None:
    """``list`` returns all tasks ordered by ``created_at, id``.

    ``created_at`` is integer seconds, so two back-to-back creates tie on it and
    the tiebreak is ``id`` ASC. ``Uuid16`` orders by raw bytes, so pick two ids
    whose byte order is deterministic (``…aa`` < ``…bb``). Ids are bare 32-char
    hex, matching what the store reads back.
    """
    id_a = "000000000000000000000000000000aa"
    id_b = "000000000000000000000000000000bb"
    store.create(
        scheduled_task_id=id_a,
        name="a",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create(
        scheduled_task_id=id_b,
        name="b",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    ids = [r.id for r in store.list()]
    assert ids == [id_a, id_b]


def test_list_active_excludes_non_active(store: SqlAlchemyScheduledTaskStore) -> None:
    """``list_active`` returns only active tasks, excluding paused/deleted."""
    store.create(
        scheduled_task_id=_uid("st_active"),
        name="active",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        state="active",
    )
    for i, other_state in enumerate(("paused", "deleted")):
        store.create(
            scheduled_task_id=_uid(f"st_{other_state}"),
            name=other_state,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state=other_state,
        )
    active_ids = [r.id for r in store.list_active()]
    assert active_ids == [_uid("st_active")]


def test_list_active_all_workspaces_includes_tenant_tasks(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Scheduler startup can discover active tasks outside ambient workspace 0."""
    with workspace_scope(42):
        task_42 = store.create(
            scheduled_task_id=_uid("st_active_ws42"),
            name="tenant",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    with workspace_scope(7):
        store.create(
            scheduled_task_id=_uid("st_paused_ws7"),
            name="paused",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state="paused",
        )

    tasks = store.list_active_all_workspaces()

    assert [(t.workspace_id, t.id) for t in tasks] == [(42, task_42.id)]


def test_list_active_all_workspaces_pages_beyond_batch_size(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The scheduler-boot scan returns EVERY active task by keyset-paging
    internally — no silent cap that would leave tasks beyond one batch un-armed."""
    store._active_boot_batch_size = 5  # force multiple pages
    total = 17
    created_ids: list[str] = []
    for i in range(total):
        task = store.create(
            scheduled_task_id=_uid(f"st_boot_{i:03d}"),
            name=f"n{i}",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        created_ids.append(task.id)

    tasks = store.list_active_all_workspaces()
    returned_ids = [t.id for t in tasks]

    assert len(returned_ids) == total
    assert set(returned_ids) == set(created_ids)  # no gaps
    assert len(returned_ids) == len(set(returned_ids))  # no dupes


# ── update ────────────────────────────────────────────────────────────────────


def test_update_changes_fields_and_stamps_updated_at(store: SqlAlchemyScheduledTaskStore) -> None:
    """``update`` mutates supplied fields and sets ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_u"),
        name="before",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(
        _uid("st_u"),
        name="after",
        rrule="FREQ=DAILY;BYHOUR=0;BYMINUTE=0",
        state="paused",
        last_run_at=1700000000,
        last_run_conversation_id=_uid("conv_x"),
    )
    assert updated is not None
    assert updated.name == "after"
    assert updated.rrule == "FREQ=DAILY;BYHOUR=0;BYMINUTE=0"
    assert updated.base_branch is None
    assert updated.state == "paused"
    assert updated.last_run_at == 1700000000
    assert updated.last_run_conversation_id == _uid("conv_x")
    assert updated.updated_at is not None


def test_update_rebinds_agent_and_keeps_run_history(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update(agent_id=...)`` switches the harness without touching past runs.

    This is what makes an in-place harness switch preferable to recreating the
    task: the run rows stay attached to the same task id.
    """
    store.create(
        scheduled_task_id=_uid("st_rebind"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag_old"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_old"),
        scheduled_task_id=_uid("st_rebind"),
        status="succeeded",
        scheduled_at=100,
        conversation_id=_uid("conv_old"),
        fired_at=101,
        finished_at=102,
    )

    updated = store.update(_uid("st_rebind"), agent_id=_uid("ag_new"))
    assert updated is not None
    assert updated.agent_id == _uid("ag_new")
    assert updated.updated_at is not None
    reread = store.get(_uid("st_rebind"))
    assert reread is not None and reread.agent_id == _uid("ag_new")

    runs, _ = store.list_runs(_uid("st_rebind"))
    assert [r.id for r in runs] == [_uid("sr_old")]
    # The completed run keeps the conversation it actually ran in.
    assert runs[0].conversation_id == _uid("conv_old")


def test_update_omitting_agent_id_leaves_the_binding_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An ordinary edit must never silently retarget the harness."""
    store.create(
        scheduled_task_id=_uid("st_keepagent"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag_keep"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_keepagent"), name="renamed")
    assert updated is not None
    assert updated.agent_id == _uid("ag_keep")


def test_update_noop_leaves_updated_at_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """An update that changes nothing does not stamp ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_noop"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    result = store.update(_uid("st_noop"), name="n")  # same value
    assert result is not None
    assert result.updated_at is None


def test_update_missing_returns_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating an unknown task returns ``None``."""
    assert store.update(_uid("st_missing"), name="x") is None


# ── delete ────────────────────────────────────────────────────────────────────


def test_delete_removes_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``delete`` removes the row and returns ``True``."""
    store.create(
        scheduled_task_id=_uid("st_del"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert store.delete(_uid("st_del")) is True
    assert store.get(_uid("st_del")) is None


def test_delete_missing_returns_false(store: SqlAlchemyScheduledTaskStore) -> None:
    """``delete`` is idempotent — returns ``False`` when nothing was removed."""
    assert store.delete(_uid("st_missing")) is False


# ── runs ──────────────────────────────────────────────────────────────────────


def test_create_run_and_list_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Runs are created and listed most-recent-first."""
    store.create(
        scheduled_task_id=_uid("st_runs"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_1"),
        scheduled_task_id=_uid("st_runs"),
        status="succeeded",
        scheduled_at=100,
        conversation_id=_uid("conv_1"),
        fired_at=101,
        finished_at=102,
    )
    store.create_run(
        run_id=_uid("sr_2"),
        scheduled_task_id=_uid("st_runs"),
        status="failed",
        scheduled_at=200,
        error="boom",
        error_code="rate_limited",
    )
    runs, next_cursor = store.list_runs(_uid("st_runs"))
    assert next_cursor is None
    assert [r.id for r in runs] == [_uid("sr_2"), _uid("sr_1")]  # scheduled_at DESC
    assert runs[0].status == "failed"
    assert runs[0].error == "boom"
    assert runs[0].error_code == "rate_limited"
    assert runs[1].error_code is None
    assert runs[1].conversation_id == _uid("conv_1")
    assert runs[1].fired_at == 101
    assert runs[1].finished_at == 102
    assert all(run.completion_contract == "transport.v1" for run in runs)
    assert all(run.task_contract_version == "legacy-unversioned.v1" for run in runs)


def test_create_run_round_trips_contract_snapshots_with_null_terminal_fields(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A pre-intent run persists immutable snapshots and no terminal decision."""
    run = store.create_run(
        run_id=_uid("sr_contract_snapshot"),
        scheduled_task_id=_uid("st_contract_snapshot"),
        status="failed",
        scheduled_at=100,
        finished_at=101,
        completion_contract="delivery_receipt.v1",
        task_contract_version="a" * 64,
    )

    assert run.completion_contract == "delivery_receipt.v1"
    assert run.task_contract_version == "a" * 64
    assert run.transport_outcome is None
    assert run.transport_error is None
    assert run.transport_error_code is None
    assert run.task_decision is None
    assert run.decision_reason_codes is None
    assert run.delivery_receipt_id is None
    assert run.delivery_request_fingerprint is None
    assert run.decision_fingerprint is None

    reread, _ = store.list_runs(_uid("st_contract_snapshot"))
    assert reread == [run]


def test_create_run_rejects_unknown_completion_contract(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A run never persists an unsupported completion-policy snapshot."""
    with pytest.raises(ValueError, match="unsupported completion contract"):
        store.create_run(
            run_id=_uid("sr_unknown_contract"),
            scheduled_task_id=_uid("st_unknown_run_contract"),
            status="failed",
            scheduled_at=100,
            completion_contract="future.v2",
        )

    assert store.list_runs(_uid("st_unknown_run_contract")) == ([], None)


@pytest.mark.parametrize(
    "task_contract_version",
    [None, "A" * 64, "a" * 63, "a" * 65, "g" * 64, "legacy-unversioned.v2"],
)
def test_create_run_rejects_invalid_task_contract_version(
    store: SqlAlchemyScheduledTaskStore,
    task_contract_version: str | None,
) -> None:
    """Only lowercase SHA-256 hex or the exact legacy sentinel is accepted."""
    with pytest.raises(ValueError, match="invalid task contract version"):
        store.create_run(
            run_id=_uid(f"sr_invalid_version_{task_contract_version}"),
            scheduled_task_id=_uid("st_invalid_version"),
            status="failed",
            scheduled_at=100,
            task_contract_version=task_contract_version,  # type: ignore[arg-type]
        )


def test_create_run_intent_atomically_stamps_task_and_inserts_running_run(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The pre-effect write binds one running occurrence to its conversation."""
    task_id = _uid("st_run_intent")
    run_id = _uid("sr_run_intent")
    conversation_id = _uid("conv_run_intent")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_run_intent"),
        timezone="UTC",
    )

    run = store.create_run_intent(
        run_id,
        task_id,
        100,
        conversation_id=conversation_id,
        fired_at=101,
        completion_contract="delivery_receipt.v1",
        task_contract_version="b" * 64,
    )

    assert run.id == run_id
    assert run.scheduled_task_id == task_id
    assert run.status == "running"
    assert run.scheduled_at == 100
    assert run.conversation_id == conversation_id
    assert run.fired_at == 101
    assert run.finished_at is None
    assert run.error is None
    assert run.error_code is None
    assert run.completion_contract == "delivery_receipt.v1"
    assert run.task_contract_version == "b" * 64
    assert run.transport_outcome is None
    assert run.transport_error is None
    assert run.transport_error_code is None
    assert run.task_decision is None
    assert run.decision_reason_codes is None
    assert run.delivery_receipt_id is None
    assert run.delivery_request_fingerprint is None
    assert run.decision_fingerprint is None

    task = store.get(task_id)
    assert task is not None
    assert task.last_run_at == 101
    assert task.last_run_conversation_id == conversation_id
    assert task.updated_at is not None
    assert store.list_runs(task_id) == ([run], None)


def test_create_run_intent_duplicate_run_rolls_back_task_stamp(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A duplicate INSERT cannot commit the preceding task UPDATE separately."""
    task_id = _uid("st_intent_rollback")
    duplicate_run_id = _uid("sr_intent_rollback")
    old_conversation_id = _uid("conv_intent_old")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_intent_rollback"),
        timezone="UTC",
    )
    store.update(
        task_id,
        last_run_at=41,
        last_run_conversation_id=old_conversation_id,
    )
    store.create_run(
        run_id=duplicate_run_id,
        scheduled_task_id=task_id,
        status="failed",
        scheduled_at=40,
        finished_at=42,
        error="prior",
        error_code="prior_code",
    )
    before_task = store.get(task_id)
    before_runs = store.list_runs(task_id)

    with pytest.raises(IntegrityError):
        store.create_run_intent(
            duplicate_run_id,
            task_id,
            100,
            conversation_id=_uid("conv_intent_new"),
            fired_at=101,
            completion_contract="transport.v1",
            task_contract_version="c" * 64,
        )

    assert store.get(task_id) == before_task
    assert store.list_runs(task_id) == before_runs


def test_create_run_intent_does_not_accept_caller_status(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The intent operation owns its running status; callers cannot override it."""
    with pytest.raises(TypeError, match="unexpected keyword argument 'status'"):
        store.create_run_intent(
            _uid("sr_intent_status"),
            _uid("st_intent_status"),
            100,
            conversation_id=_uid("conv_intent_status"),
            fired_at=101,
            completion_contract="transport.v1",
            task_contract_version="d" * 64,
            status="succeeded",  # type: ignore[call-arg]
        )


def test_create_run_intent_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An intent cannot stamp or bind a task owned by another workspace."""
    task_id = _uid("st_intent_workspace")
    run_id = _uid("sr_intent_workspace")
    with workspace_scope(11):
        store.create(
            scheduled_task_id=task_id,
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag_intent_workspace"),
            timezone="UTC",
        )

    with pytest.raises(ValueError, match="scheduled task not found"):
        store.create_run_intent(
            run_id,
            task_id,
            100,
            conversation_id=_uid("conv_intent_workspace"),
            fired_at=101,
            completion_contract="transport.v1",
            task_contract_version="4" * 64,
        )
    assert store.list_runs(task_id) == ([], None)

    with workspace_scope(11):
        run = store.create_run_intent(
            run_id,
            task_id,
            100,
            conversation_id=_uid("conv_intent_workspace"),
            fired_at=101,
            completion_contract="transport.v1",
            task_contract_version="4" * 64,
        )
        assert run.status == "running"


def test_list_runs_cursor_pagination(store: SqlAlchemyScheduledTaskStore) -> None:
    """Paging by (limit, after_id) returns every run exactly once, newest-first,
    with a null cursor on the last page — no gaps, no dupes."""
    store.create(
        scheduled_task_id=_uid("st_page"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    total = 25
    expected_newest_first: list[str] = []
    for i in range(total):
        rid = _uid(f"sr_page_{i:03d}")
        store.create_run(
            run_id=rid,
            scheduled_task_id=_uid("st_page"),
            status="succeeded",
            scheduled_at=1000 + i,
        )
        expected_newest_first.insert(0, rid)

    collected: list[str] = []
    after: str | None = None
    pages = 0
    while True:
        runs, after = store.list_runs(_uid("st_page"), limit=10, after_id=after)
        collected.extend(r.id for r in runs)
        pages += 1
        if after is None:
            break
        assert pages < 10, "pagination did not terminate"

    assert collected == expected_newest_first
    # 25 rows / page 10 -> 3 pages (10, 10, 5), last page has null cursor.
    assert pages == 3


def test_list_runs_cursor_pagination_ties_on_scheduled_at(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """When many runs share a scheduled_at, the (scheduled_at, id) keyset still
    walks every row once (id tiebreak), proving an id-only cursor would be wrong."""
    store.create(
        scheduled_task_id=_uid("st_ties"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    ids = [_uid(f"sr_tie_{i:03d}") for i in range(15)]
    for rid in ids:
        store.create_run(
            run_id=rid,
            scheduled_task_id=_uid("st_ties"),
            status="succeeded",
            scheduled_at=500,
        )
    expected = sorted(ids, reverse=True)  # id DESC when scheduled_at is equal

    collected: list[str] = []
    after: str | None = None
    while True:
        runs, after = store.list_runs(_uid("st_ties"), limit=4, after_id=after)
        collected.extend(r.id for r in runs)
        if after is None:
            break
    assert collected == expected


def test_list_runs_scoped_to_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``list_runs`` only returns runs for the requested task."""
    for rid in ("st_x", "st_y"):
        store.create(
            scheduled_task_id=_uid(rid),
            name=rid,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    store.create_run(
        run_id=_uid("sr_x"), scheduled_task_id=_uid("st_x"), status="scheduled", scheduled_at=1
    )
    store.create_run(
        run_id=_uid("sr_y"), scheduled_task_id=_uid("st_y"), status="scheduled", scheduled_at=1
    )
    assert [r.id for r in store.list_runs(_uid("st_x"))[0]] == [_uid("sr_x")]


def test_list_runs_empty_for_unknown_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """A task with no runs (or an unknown id) yields an empty list and no cursor."""
    assert store.list_runs(_uid("st_none")) == ([], None)


def test_run_status_round_trips_as_string(store: SqlAlchemyScheduledTaskStore) -> None:
    """Every valid status name survives the string→int→string round trip.

    The entity exposes ``status`` as a string; the column stores an int code.
    The store translates at the boundary, so what goes in comes back out
    unchanged for every member of the closed set.
    """
    store.create(
        scheduled_task_id=_uid("st_rt"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    for i, name in enumerate(("scheduled", "running", "succeeded", "failed", "skipped")):
        run = store.create_run(
            run_id=_uid(f"sr_{i}"),
            scheduled_task_id=_uid("st_rt"),
            status=name,
            scheduled_at=i,
        )
        assert run.status == name
        assert isinstance(run.status, str)


def test_create_run_rejects_invalid_status_name(store: SqlAlchemyScheduledTaskStore) -> None:
    """An unknown status name is rejected by the codec (never reaches the DB)."""
    store.create(
        scheduled_task_id=_uid("st_bad"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    with pytest.raises(ValueError, match=r"scheduled_task_runs\.status"):
        store.create_run(
            run_id=_uid("sr_bad"),
            scheduled_task_id=_uid("st_bad"),
            status="bogus",
            scheduled_at=1,
        )


# ── update: sentinel / NULL-clear behaviour (Finding 1) ──────────────────────


def test_update_host_id_can_be_cleared_to_null(store: SqlAlchemyScheduledTaskStore) -> None:
    """Passing ``host_id=None`` explicitly clears the column to NULL (set→NULL)."""
    store.create(
        scheduled_task_id=_uid("st_clear_host"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        host_id=_uid("host_abc"),
    )
    updated = store.update(_uid("st_clear_host"), host_id=None)
    assert updated is not None
    assert updated.execution_target == "connected_host"
    assert updated.host_id is None
    fetched = store.get(_uid("st_clear_host"))
    assert fetched is not None
    assert fetched.host_id is None


def test_update_overrides_can_be_cleared_to_null(store: SqlAlchemyScheduledTaskStore) -> None:
    """Passing ``None`` for an override clears it to NULL (set→agent default).

    Covers the security-relevant case: a task launched with
    ``permission_mode="bypassPermissions"`` must be resettable to the agent
    default through the same edit-then-save path the dialog uses (control reset
    to Default → the API sends an explicit ``null``). Same for model/effort.
    """
    store.create(
        scheduled_task_id=_uid("st_clear_ovr"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        model_override="opus",
        reasoning_effort="high",
        permission_mode="bypassPermissions",
    )
    updated = store.update(
        _uid("st_clear_ovr"),
        model_override=None,
        reasoning_effort=None,
        permission_mode=None,
    )
    assert updated is not None
    assert updated.model_override is None
    assert updated.reasoning_effort is None
    assert updated.permission_mode is None
    fetched = store.get(_uid("st_clear_ovr"))
    assert fetched is not None
    assert fetched.permission_mode is None


def test_update_omitting_overrides_leaves_them_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Omitting the override params does NOT clear them (sentinel = unchanged)."""
    store.create(
        scheduled_task_id=_uid("st_keep_ovr"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        model_override="opus",
        reasoning_effort="high",
        permission_mode="acceptEdits",
    )
    # Update name only — the overrides must be untouched.
    updated = store.update(_uid("st_keep_ovr"), name="renamed")
    assert updated is not None
    assert updated.model_override == "opus"
    assert updated.reasoning_effort == "high"
    assert updated.permission_mode == "acceptEdits"


def test_update_last_run_conversation_id_can_be_cleared_to_null(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Passing ``last_run_conversation_id=None`` explicitly nulls the column."""
    store.create(
        scheduled_task_id=_uid("st_clear_conv"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.update(_uid("st_clear_conv"), last_run_conversation_id=_uid("conv_abc"))
    updated = store.update(_uid("st_clear_conv"), last_run_conversation_id=None)
    assert updated is not None
    assert updated.last_run_conversation_id is None
    fetched = store.get(_uid("st_clear_conv"))
    assert fetched is not None
    assert fetched.last_run_conversation_id is None


def test_update_omitting_nullable_param_leaves_field_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Omitting ``host_id`` / ``last_run_conversation_id`` does NOT change them."""
    store.create(
        scheduled_task_id=_uid("st_omit"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        host_id=_uid("host_keep"),
    )
    store.update(_uid("st_omit"), last_run_conversation_id=_uid("conv_keep"))
    # Update name only — host_id and last_run_conversation_id must be untouched.
    updated = store.update(_uid("st_omit"), name="new_name")
    assert updated is not None
    assert updated.host_id == _uid("host_keep")
    assert updated.last_run_conversation_id == _uid("conv_keep")


def test_update_clearing_already_null_field_is_noop_for_updated_at(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Clearing a field that is already NULL does not stamp ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_null_noop"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    # host_id starts NULL; passing None should be a no-op (no updated_at).
    result = store.update(_uid("st_null_noop"), host_id=None)
    assert result is not None
    assert result.updated_at is None


# ── delete: cascade cleanup of runs (Finding 2) ──────────────────────────────


def test_delete_also_removes_associated_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Deleting a task removes all of its runs."""
    store.create(
        scheduled_task_id=_uid("st_del_runs"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_del_1"),
        scheduled_task_id=_uid("st_del_runs"),
        status="succeeded",
        scheduled_at=1,
    )
    store.create_run(
        run_id=_uid("sr_del_2"),
        scheduled_task_id=_uid("st_del_runs"),
        status="failed",
        scheduled_at=2,
    )
    assert len(store.list_runs(_uid("st_del_runs"))[0]) == 2
    store.delete(_uid("st_del_runs"))
    assert store.list_runs(_uid("st_del_runs")) == ([], None)


def test_delete_does_not_remove_other_tasks_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Deleting task A must not affect task B's runs."""
    for tid in ("st_a_scope", "st_b_scope"):
        store.create(
            scheduled_task_id=_uid(tid),
            name=tid,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid(f"sr_{tid}"),
            scheduled_task_id=_uid(tid),
            status="scheduled",
            scheduled_at=1,
        )
    store.delete(_uid("st_a_scope"))
    assert store.list_runs(_uid("st_a_scope")) == ([], None)
    remaining, _ = store.list_runs(_uid("st_b_scope"))
    assert len(remaining) == 1
    assert remaining[0].id == _uid("sr_st_b_scope")


# ── update_run (terminal transition + idempotency) ───────────────────────────


def _seed_running_run(store: SqlAlchemyScheduledTaskStore, seed: str) -> str:
    """Create a task + a ``running`` run for it; return the run id."""
    store.create(
        scheduled_task_id=_uid(f"task_{seed}"),
        name=seed,
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    run_id = _uid(f"run_{seed}")
    store.create_run(
        run_id=run_id,
        scheduled_task_id=_uid(f"task_{seed}"),
        status="running",
        scheduled_at=100,
        conversation_id=_uid(f"conv_{seed}"),
        fired_at=101,
    )
    return run_id


def _terminal_decision(
    *,
    completion_contract: str = "transport.v1",
    transport_outcome: str = "completed",
    decision: str = "accepted",
    reason_codes: tuple[str, ...] = (),
    delivery_receipt_id: str | None = None,
    delivery_request_fingerprint: str | None = None,
    decision_fingerprint: str = "e" * 64,
) -> TerminalDecision:
    """Build a literal terminal decision for persistence-boundary tests."""
    return TerminalDecision(
        completion_contract=completion_contract,
        transport_outcome=transport_outcome,
        decision=decision,
        reason_codes=reason_codes,
        delivery_receipt_id=delivery_receipt_id,
        delivery_request_fingerprint=delivery_request_fingerprint,
        decision_fingerprint=decision_fingerprint,
    )


def test_finalize_run_accepted_persists_terminal_decision_atomically(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An accepted decision writes the whole terminal projection together."""
    run_id = _seed_running_run(store, "finalize_accepted")
    historical = store.list_runs(_uid("task_finalize_accepted"))[0][0]
    assert historical.decision_reason_codes is None
    decision = _terminal_decision()

    finalized = store.finalize_run(run_id, decision=decision, finished_at=202)

    assert finalized is not None
    assert finalized.status == "succeeded"
    assert finalized.finished_at == 202
    assert finalized.error is None
    assert finalized.error_code is None
    assert finalized.transport_outcome == "completed"
    assert finalized.transport_error is None
    assert finalized.transport_error_code is None
    assert finalized.task_decision == "accepted"
    assert finalized.decision_reason_codes == ()
    assert finalized.delivery_receipt_id is None
    assert finalized.delivery_request_fingerprint is None
    assert finalized.decision_fingerprint == "e" * 64
    with store._engine.connect() as connection:
        stored_reasons = connection.execute(
            sa.select(SqlScheduledTaskRun.decision_reason_codes).where(
                SqlScheduledTaskRun.workspace_id == 0,
                SqlScheduledTaskRun.id == run_id,
            )
        ).scalar_one()
    assert stored_reasons == "[]"
    reread = store.list_runs(_uid("task_finalize_accepted"))[0][0]
    assert reread == finalized


def test_finalize_run_rejected_projects_compatibility_failure(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A semantic rejection stores structured evidence and legacy failure fields."""
    run_id = _seed_running_run(store, "finalize_rejected")
    decision = _terminal_decision(
        completion_contract="delivery_receipt.v1",
        decision="rejected",
        reason_codes=("TARGET_DRIFT", "REVIEW_NOT_APPROVED"),
        delivery_receipt_id="receipt-1",
        delivery_request_fingerprint="f" * 64,
        decision_fingerprint="1" * 64,
    )

    finalized = store.finalize_run(
        run_id,
        decision=decision,
        finished_at=303,
        transport_error="raw transport detail",
        transport_error_code="raw_transport_code",
    )

    assert finalized is not None
    assert finalized.status == "failed"
    assert finalized.error == (
        "scheduled task decision rejected: TARGET_DRIFT, REVIEW_NOT_APPROVED"
    )
    assert finalized.error_code == "task_rejected"
    assert finalized.transport_outcome == "completed"
    assert finalized.transport_error == "raw transport detail"
    assert finalized.transport_error_code == "raw_transport_code"
    assert finalized.task_decision == "rejected"
    assert finalized.decision_reason_codes == (
        "TARGET_DRIFT",
        "REVIEW_NOT_APPROVED",
    )
    assert finalized.delivery_receipt_id == "receipt-1"
    assert finalized.delivery_request_fingerprint == "f" * 64
    assert finalized.decision_fingerprint == "1" * 64


def test_finalize_run_governed_ambiguous_projects_semantic_failure(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A governed ambiguity receives its distinct compatibility code."""
    run_id = _seed_running_run(store, "finalize_governed_ambiguous")
    decision = _terminal_decision(
        completion_contract="delivery_receipt.v1",
        decision="ambiguous",
        reason_codes=("MISSING_DELIVERY_RECEIPT",),
        decision_fingerprint="2" * 64,
    )

    finalized = store.finalize_run(run_id, decision=decision, finished_at=404)

    assert finalized is not None
    assert finalized.status == "failed"
    assert finalized.error == ("scheduled task decision ambiguous: MISSING_DELIVERY_RECEIPT")
    assert finalized.error_code == "task_decision_ambiguous"
    assert finalized.task_decision == "ambiguous"
    assert finalized.decision_reason_codes == ("MISSING_DELIVERY_RECEIPT",)


def test_finalize_run_reason_order_and_compact_json_round_trip(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Reason ordering survives a compact authoritative JSON representation."""
    run_id = _seed_running_run(store, "finalize_reason_order")
    decision = _terminal_decision(
        completion_contract="delivery_receipt.v1",
        decision="rejected",
        reason_codes=("FIRST", "SECOND"),
        decision_fingerprint="5" * 64,
    )

    finalized = store.finalize_run(run_id, decision=decision, finished_at=606)

    assert finalized is not None
    assert finalized.decision_reason_codes == ("FIRST", "SECOND")
    with store._engine.connect() as connection:
        stored_json = connection.execute(
            sa.select(SqlScheduledTaskRun.decision_reason_codes).where(
                SqlScheduledTaskRun.workspace_id == 0,
                SqlScheduledTaskRun.id == run_id,
            )
        ).scalar_one()
    assert stored_json == '["FIRST","SECOND"]'


def test_finalize_run_semantic_compatibility_error_is_bounded(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The legacy semantic summary is capped while structured reasons stay whole."""
    run_id = _seed_running_run(store, "finalize_bounded_error")
    long_reason = "X" * 600
    decision = _terminal_decision(
        completion_contract="delivery_receipt.v1",
        decision="rejected",
        reason_codes=(long_reason,),
        decision_fingerprint="b" * 64,
    )

    finalized = store.finalize_run(run_id, decision=decision, finished_at=650)

    assert finalized is not None
    assert finalized.error is not None
    assert len(finalized.error) == 512
    assert finalized.decision_reason_codes == (long_reason,)


def test_finalize_run_second_finalizer_cannot_overwrite_first(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A terminal row rejects a later finalizer and preserves its fingerprint."""
    run_id = _seed_running_run(store, "finalize_once")
    first = store.finalize_run(
        run_id,
        decision=_terminal_decision(decision_fingerprint="6" * 64),
        finished_at=700,
    )
    second = store.finalize_run(
        run_id,
        decision=_terminal_decision(
            completion_contract="delivery_receipt.v1",
            decision="rejected",
            reason_codes=("LATE",),
            decision_fingerprint="7" * 64,
        ),
        finished_at=999,
    )

    assert first is not None
    assert second is None
    durable = store.list_runs(_uid("task_finalize_once"))[0][0]
    assert durable.status == "succeeded"
    assert durable.finished_at == 700
    assert durable.decision_fingerprint == "6" * 64


def test_finalize_run_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A finalizer cannot see a running row owned by another workspace."""
    with workspace_scope(11):
        run_id = _seed_running_run(store, "finalize_workspace")
    decision = _terminal_decision(decision_fingerprint="8" * 64)

    assert store.finalize_run(run_id, decision=decision, finished_at=800) is None
    with workspace_scope(11):
        finalized = store.finalize_run(run_id, decision=decision, finished_at=800)
        assert finalized is not None
        assert finalized.decision_fingerprint == "8" * 64


def test_finalize_run_race_has_exactly_one_durable_winner(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Two synchronized stores race through one conditional SQL winner."""
    run_id = _seed_running_run(store, "finalize_race")
    other_store = SqlAlchemyScheduledTaskStore(store.storage_location)
    barrier = threading.Barrier(2, timeout=10.0)
    lock = threading.Lock()
    results: list[ScheduledTaskRun | None] = []
    errors: list[BaseException] = []
    decisions = (
        _terminal_decision(decision_fingerprint="9" * 64),
        _terminal_decision(
            completion_contract="delivery_receipt.v1",
            decision="rejected",
            reason_codes=("RACING_REJECTION",),
            decision_fingerprint="a" * 64,
        ),
    )

    def _finalize(
        candidate_store: SqlAlchemyScheduledTaskStore,
        decision: TerminalDecision,
        finished_at: int,
    ) -> None:
        try:
            barrier.wait()
            result = candidate_store.finalize_run(
                run_id,
                decision=decision,
                finished_at=finished_at,
            )
            with lock:
                results.append(result)
        except BaseException as exc:  # pragma: no cover - asserted below
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=_finalize, args=(store, decisions[0], 901)),
        threading.Thread(target=_finalize, args=(other_store, decisions[1], 902)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    durable = store.list_runs(_uid("task_finalize_race"))[0][0]
    assert durable == winners[0]


@pytest.mark.parametrize("transport_outcome", ["failed", "unknown"])
def test_finalize_run_legacy_ambiguous_preserves_transport_compatibility(
    store: SqlAlchemyScheduledTaskStore,
    transport_outcome: str,
) -> None:
    """Legacy transport ambiguity preserves compatibility error bytes exactly."""
    run_id = _seed_running_run(store, f"finalize_legacy_{transport_outcome}")
    raw_error = "  legacy transport detail\nΩ  "
    raw_error_code = f"legacy_{transport_outcome}_code"
    decision = _terminal_decision(
        transport_outcome=transport_outcome,
        decision="ambiguous",
        reason_codes=(f"TRANSPORT_{transport_outcome.upper()}",),
        decision_fingerprint="3" * 64,
    )

    finalized = store.finalize_run(
        run_id,
        decision=decision,
        finished_at=505,
        transport_error=raw_error,
        transport_error_code=raw_error_code,
    )

    assert finalized is not None
    assert finalized.status == "failed"
    assert finalized.error == raw_error
    assert finalized.error_code == raw_error_code
    assert finalized.transport_outcome == transport_outcome
    assert finalized.transport_error == raw_error
    assert finalized.transport_error_code == raw_error_code
    assert finalized.task_decision == "ambiguous"


def test_update_run_transitions_running_to_succeeded(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` flips a ``running`` run to ``succeeded`` with finished_at."""
    run_id = _seed_running_run(store, "ok")
    updated = store.update_run(run_id, status="succeeded", finished_at=202)
    assert updated is not None
    assert updated.status == "succeeded"
    assert updated.finished_at == 202
    assert updated.error is None and updated.error_code is None


def test_update_run_transitions_running_to_failed_with_code(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` flips a ``running`` run to ``failed`` carrying error detail."""
    run_id = _seed_running_run(store, "bad")
    updated = store.update_run(
        run_id, status="failed", finished_at=303, error="boom", error_code="incomplete"
    )
    assert updated is not None
    assert updated.status == "failed"
    assert updated.finished_at == 303
    assert updated.error == "boom"
    assert updated.error_code == "incomplete"


def test_update_run_is_idempotent_on_already_terminal(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A second ``update_run`` on an already-terminal run is a no-op (returns None).

    The conditional ``WHERE status = running`` guard means a run advanced to a
    terminal state — by a prior sweep or a fire-time write — is never
    clobbered, and two concurrent sweeps cannot double-transition it.
    """
    run_id = _seed_running_run(store, "once")
    first = store.update_run(run_id, status="succeeded", finished_at=202)
    assert first is not None and first.status == "succeeded"
    # Second attempt (e.g. a racing sweep) must not overwrite it.
    second = store.update_run(run_id, status="failed", finished_at=999, error_code="incomplete")
    assert second is None
    # State is unchanged from the first transition.
    run = store.list_runs(_uid("task_once"))[0][0]
    assert run.status == "succeeded"
    assert run.finished_at == 202
    assert run.error_code is None


def test_update_run_unknown_run_returns_none(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` on a missing run id returns ``None``."""
    assert store.update_run(_uid("nope"), status="succeeded", finished_at=1) is None


# ── list_running_runs_for_tasks (lazy-on-read LIST backstop source) ──────────


def test_list_running_runs_for_tasks_filters_status_and_tasks(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Returns only ``running`` runs, and only for the requested tasks.

    Powers the LIST endpoint's lazy stale backstop: the route passes the
    owner's task ids and gets back their still-``running`` runs to age-check.
    """
    for seed in ("a", "b"):
        store.create(
            scheduled_task_id=_uid(f"task_{seed}"),
            name=seed,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    # task_a: one running + one terminal run.
    store.create_run(
        run_id=_uid("run_a_running"),
        scheduled_task_id=_uid("task_a"),
        status="running",
        scheduled_at=100,
    )
    store.create_run(
        run_id=_uid("run_a_done"),
        scheduled_task_id=_uid("task_a"),
        status="succeeded",
        scheduled_at=90,
        finished_at=95,
    )
    # task_b: one running run.
    store.create_run(
        run_id=_uid("run_b_running"),
        scheduled_task_id=_uid("task_b"),
        status="running",
        scheduled_at=200,
    )

    got = store.list_running_runs_for_tasks([_uid("task_a"), _uid("task_b")])
    ids = {r.id for r in got}
    assert ids == {_uid("run_a_running"), _uid("run_b_running")}  # terminal excluded
    # Ordered scheduled_at DESC (run_b scheduled_at=200 > run_a=100).
    assert got[0].id == _uid("run_b_running")


def test_list_running_runs_for_tasks_empty_ids_returns_empty(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An empty task-id list short-circuits to an empty result (no query)."""
    assert store.list_running_runs_for_tasks([]) == []


def test_list_running_runs_for_tasks_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task's running run is invisible from another workspace."""
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("task_w11"),
            name="w11",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("run_w11"),
            scheduled_task_id=_uid("task_w11"),
            status="running",
            scheduled_at=100,
        )
    # Default workspace cannot see the workspace-11 run.
    assert store.list_running_runs_for_tasks([_uid("task_w11")]) == []
    with workspace_scope(11):
        got = store.list_running_runs_for_tasks([_uid("task_w11")])
        assert [r.id for r in got] == [_uid("run_w11")]


# ── list_latest_run_status_for_tasks (Tasks-list completion badge source) ─────


def test_list_latest_run_status_for_tasks_returns_most_recent_status(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Returns each task's single most-recent run status by scheduled_at DESC.

    Powers the Tasks-list completion badge in one windowed query. A task with a
    terminal run followed by a newer run reports the NEWER run's status (so a
    run-now firing becomes the badge as soon as it is recorded).
    """
    for seed in ("a", "b"):
        store.create(
            scheduled_task_id=_uid(f"lst_{seed}"),
            name=seed,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    # task_a: an older succeeded run, then a newer failed run — failed wins.
    store.create_run(
        run_id=_uid("lst_a_old"),
        scheduled_task_id=_uid("lst_a"),
        status="succeeded",
        scheduled_at=100,
        finished_at=105,
    )
    store.create_run(
        run_id=_uid("lst_a_new"),
        scheduled_task_id=_uid("lst_a"),
        status="failed",
        scheduled_at=200,
        finished_at=205,
    )
    # task_b: a single running run.
    store.create_run(
        run_id=_uid("lst_b_run"),
        scheduled_task_id=_uid("lst_b"),
        status="running",
        scheduled_at=150,
    )

    got = store.list_latest_run_status_for_tasks([_uid("lst_a"), _uid("lst_b")])
    assert got == {_uid("lst_a"): "failed", _uid("lst_b"): "running"}


def test_list_latest_run_status_tiebreaks_on_id_desc(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Two runs at the SAME scheduled_at break the tie on id DESC.

    Mirrors ``list_runs``' compound ``(scheduled_at DESC, id DESC)`` order so the
    reported status matches the run that heads that task's history.
    """
    store.create(
        scheduled_task_id=_uid("lst_tie"),
        name="tie",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    # Same scheduled_at; the store orders id DESC, so whichever id sorts higher
    # is "latest". Compute that deterministically and assert its status wins.
    low_id, high_id = sorted([_uid("tie_x"), _uid("tie_y")])
    store.create_run(
        run_id=low_id,
        scheduled_task_id=_uid("lst_tie"),
        status="succeeded",
        scheduled_at=300,
        finished_at=305,
    )
    store.create_run(
        run_id=high_id,
        scheduled_task_id=_uid("lst_tie"),
        status="skipped",
        scheduled_at=300,
    )
    got = store.list_latest_run_status_for_tasks([_uid("lst_tie")])
    assert got == {_uid("lst_tie"): "skipped"}


def test_list_latest_run_status_omits_tasks_with_no_runs(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task that has never run is absent from the map (badge → never run)."""
    store.create(
        scheduled_task_id=_uid("lst_norun"),
        name="norun",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert store.list_latest_run_status_for_tasks([_uid("lst_norun")]) == {}


def test_list_latest_run_status_empty_ids_returns_empty(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An empty task-id list short-circuits to an empty map (no query)."""
    assert store.list_latest_run_status_for_tasks([]) == {}


def test_list_latest_run_status_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task's runs are invisible to the latest-status query from another workspace."""
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("lst_w11"),
            name="w11",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("lst_w11_run"),
            scheduled_task_id=_uid("lst_w11"),
            status="succeeded",
            scheduled_at=100,
            finished_at=105,
        )
    assert store.list_latest_run_status_for_tasks([_uid("lst_w11")]) == {}
    with workspace_scope(11):
        assert store.list_latest_run_status_for_tasks([_uid("lst_w11")]) == {
            _uid("lst_w11"): "succeeded"
        }


# ── get_running_run_by_conversation (event-hook reverse lookup) ───────────────


def test_get_running_run_by_conversation_returns_running_run(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The reverse lookup finds the ``running`` run for a conversation."""
    run_id = _seed_running_run(store, "hook")
    found = store.get_running_run_by_conversation(_uid("conv_hook"))
    assert found is not None
    assert found.id == run_id
    assert found.status == "running"


def test_get_running_run_by_conversation_none_when_terminal(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Once the run is terminal the reverse lookup returns ``None`` (hook no-op).

    This is what makes the event hook idempotent: a second terminal edge finds
    no ``running`` run to transition.
    """
    run_id = _seed_running_run(store, "term")
    store.update_run(run_id, status="succeeded", finished_at=202)
    assert store.get_running_run_by_conversation(_uid("conv_term")) is None


def test_get_running_run_by_conversation_none_for_unknown_conversation(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An interactive (non-scheduled) conversation has no run → ``None``."""
    assert store.get_running_run_by_conversation(_uid("conv_absent")) is None


def test_get_running_run_by_conversation_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The lookup filters on the current workspace, like every other store read.

    A run seeded in workspace 11 is invisible from the default workspace and
    visible only inside its own ``workspace_scope`` — the property the event
    hook relies on to write to the fired run's workspace.
    """
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("task_ws"),
            name="ws",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("run_ws"),
            scheduled_task_id=_uid("task_ws"),
            status="running",
            scheduled_at=100,
            conversation_id=_uid("conv_ws"),
        )
    # Default workspace cannot see the workspace-11 run.
    assert store.get_running_run_by_conversation(_uid("conv_ws")) is None
    # Inside its own scope it resolves.
    with workspace_scope(11):
        found = store.get_running_run_by_conversation(_uid("conv_ws"))
        assert found is not None and found.id == _uid("run_ws")
