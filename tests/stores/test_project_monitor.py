"""Monitoring is a durable property of the project, not of an owner's profile blob."""

from uuid import uuid4

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.stores.project_monitor import (
    APPROVAL_REQUIRED,
    EMERGENCY_STOPPED,
    ProjectMonitorStore,
)


@pytest.fixture
def monitors(tmp_path):
    return ProjectMonitorStore(f"sqlite:///{tmp_path / 'monitor.db'}")


def test_upsert_is_idempotent_and_survives_reopen(monitors):
    first = monitors.upsert_enabled("root", "alice")
    again = monitors.upsert_enabled("root")
    assert first == again
    assert again["enabled"] is True and again["owner_id"] == "alice"
    assert again["paused_reason"] is None and again["revision"] == 0
    reopened = ProjectMonitorStore(monitors.storage_location)
    assert reopened.get("root") == again
    assert reopened.get("missing") is None


def test_pause_records_reason_and_upsert_never_rearms_it(monitors):
    monitors.upsert_enabled("root", "alice")
    paused = monitors.pause("root", APPROVAL_REQUIRED, now=10.0)
    assert paused["paused_reason"] == APPROVAL_REQUIRED
    assert paused["last_outcome"] == APPROVAL_REQUIRED and paused["last_tick_at"] == 10.0
    # A queue republish or a Jarvis re-track re-enables monitoring but must not
    # silently lift the pause; only an explicit resume clears the reason.
    assert monitors.upsert_enabled("root", "alice")["paused_reason"] == APPROVAL_REQUIRED
    resumed = monitors.resume("root", now=11.0)
    assert resumed["paused_reason"] is None and resumed["enabled"] is True
    assert resumed["revision"] > paused["revision"]
    with pytest.raises(ValueError):
        monitors.pause("root", "because")
    assert monitors.pause("missing", EMERGENCY_STOPPED) is None
    assert monitors.resume("missing") is None


def test_record_tick_keeps_outcome_and_time(monitors):
    monitors.upsert_enabled("root", "alice")
    row = monitors.record_tick("root", "checked", now=42.5)
    assert row["last_outcome"] == "checked" and row["last_tick_at"] == 42.5
    assert monitors.record_tick("missing", "checked") is None


def test_list_enabled_spans_workspaces_and_skips_disabled(monitors):
    monitors.upsert_enabled("a", "alice")
    monitors.upsert_enabled("b", "alice")
    monitors.disable("b")
    with workspace_scope(7):
        monitors.upsert_enabled("c", "carol")
    rows = monitors.list_enabled()
    assert [(row["workspace_id"], row["project_session_id"]) for row in rows] == [
        (0, "a"),
        (7, "c"),
    ]
    with workspace_scope(7):
        assert monitors.get("a") is None


def test_queue_publish_creates_the_monitor_row_in_the_same_store(tmp_path):
    from omnigent.stores.project_governance_store import ProjectGovernanceStore
    from omnigent.stores.project_work_queue import ProjectWorkQueueStore
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
    from tests.orchestration.test_project_governance import state
    from tests.orchestration.test_project_work_queue import node

    uri = f"sqlite:///{tmp_path / 'queue.db'}"
    governance = ProjectGovernanceStore(uri)
    snapshot = state()
    root = uuid4().hex
    snapshot.update(root_session_id=root, phase="ready")
    governance.create(snapshot)
    tasks = SqlAlchemyTaskStore(uri)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    ProjectWorkQueueStore(uri).publish(root, [node("a", "dev")], expected_revision=0)
    row = ProjectMonitorStore(uri).get(root)
    assert row is not None and row["enabled"] is True


def test_jarvis_project_tracking_creates_monitor_rows(tmp_path):
    from omnigent.stores.jarvis_store import JarvisStore

    uri = f"sqlite:///{tmp_path / 'jarvis.db'}"
    store = JarvisStore(uri)
    store.reserve("alice")
    store.activate("alice")
    store.track(
        "alice", {"session_id": "project", "title": "T", "workspace": "/w", "host_id": None}
    )
    sid = store.reserve_discussion("alice", "req", title="d", host_id="host", workspace="/p")
    store.activate_discussion("alice", sid)
    store.reserve_council(
        "alice", sid, {"session_id": "council", "title": "c", "host_id": "host", "workspace": "/p"}
    )
    monitors = ProjectMonitorStore(uri)
    assert monitors.get("project")["owner_id"] == "alice"
    assert monitors.get("council")["owner_id"] == "alice"
