"""Queue persistence must not lose task identity or admit duplicate consumers."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from omnigent.orchestration.project_governance import transition
from omnigent.orchestration.project_work_queue import QueueError
from omnigent.stores.project_governance_store import ProjectGovernanceStore
from omnigent.stores.project_work_queue import ProjectWorkQueueStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.orchestration.test_project_governance import state
from tests.orchestration.test_project_work_queue import node


@pytest.fixture
def queue(tmp_path):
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
    return ProjectWorkQueueStore(uri), governance, tasks, root


def test_publish_persists_real_tasks_and_restart_keeps_identity(queue):
    store, governance, tasks, root = queue
    graph = store.publish(root, [node("a", "dev")], expected_revision=0)
    task = tasks.get(graph["nodes"]["a"]["task_id"])
    assert task is not None and task.state == "ready"
    assert task.parent_task_id is not None
    assert task.conversation_id is None
    reopened = ProjectWorkQueueStore(governance.storage_location)
    assert reopened.read(root) == graph


def test_concurrent_consumers_claim_a_node_only_once(queue):
    store, _, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: store.claim(root), range(4)))
    assert sum(claim is not None for claim in claims) == 1
    assert store.read(root)["nodes"]["a"]["state"] == "claimed"


def test_invalid_graph_does_not_create_orphan_tasks(queue):
    store, governance, tasks, root = queue
    before = len(tasks.list_tasks())
    with pytest.raises(QueueError):
        store.publish(root, [node("a", "dev", ["missing"])], expected_revision=0)
    assert len(tasks.list_tasks()) == before
    assert governance.get_for_session(root)["revision"] == 0


def test_republishing_active_queue_never_discards_work(queue):
    store, _, _, root = queue
    first = store.publish(root, [node("a", "dev")], expected_revision=0)
    with pytest.raises(QueueError):
        store.publish(root, [node("b", "dev")], expected_revision=1)
    assert store.read(root) == first


def test_governance_binding_starts_the_exact_queued_task_atomically(queue):
    store, governance, tasks, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    claim = store.claim(root)
    before = governance.get_for_session(root)
    child = uuid4().hex
    updated = transition(
        before,
        root,
        "bind",
        {
            "reservation_id": claim["reservation_id"],
            "session_id": child,
        },
    )
    governance.save(updated, expected_revision=before["revision"])
    task = tasks.get(claim["task_id"])
    assert task.state == "running"
    assert task.conversation_id == child
    assert store.read(root)["nodes"]["a"]["session_id"] == child


def test_roster_revision_cannot_orphan_queued_tasks(queue):
    store, governance, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    with pytest.raises(ValueError, match="queue"):
        transition(governance.get_for_session(root), root, "revise", {})


def test_launch_claim_is_consumed_once(queue):
    store, _, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    claim = store.claim(root)
    store.begin(root, claim["reservation_id"])
    with pytest.raises(QueueError):
        store.begin(root, claim["reservation_id"])


def test_pause_prevents_claim_and_is_durable(queue):
    store, governance, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    store.pause(root, True)
    assert store.claim(root) is None
    assert ProjectWorkQueueStore(governance.storage_location).read(root)["paused"] is True


def test_self_reported_completion_never_unlocks_dependency(queue):
    store, governance, tasks, root = queue
    store.publish(root, [node("a", "dev"), node("b", "dev", ["a"])], expected_revision=0)
    claim = store.claim(root)
    before = governance.get_for_session(root)
    bound = transition(
        before,
        root,
        "bind",
        {
            "reservation_id": claim["reservation_id"],
            "session_id": uuid4().hex,
        },
    )
    governance.save(bound, expected_revision=before["revision"])
    tasks.record_check(claim["task_id"], outcome="passed", provenance="agent_reported")
    tasks.transition(claim["task_id"], "succeeded", terminal_reason="reported")
    before = governance.get_for_session(root)
    released = transition(before, root, "release", {"reservation_id": claim["reservation_id"]})
    governance.save(released, expected_revision=before["revision"])
    graph = store.observe(root)
    assert graph["nodes"]["a"]["state"] == "blocked"
    assert store.claim(root) is None


def test_retire_cancels_unstarted_tasks_and_preserves_replan_history(queue):
    store, governance, tasks, root = queue
    first = store.publish(root, [node("a", "dev")], expected_revision=0)
    retired = store.retire(root)
    assert retired["id"] == first["id"]
    assert tasks.get(first["nodes"]["a"]["task_id"]).state == "abandoned"
    state = governance.get_for_session(root)
    assert state["work_queue"] is None
    assert state["queue_history"][0]["nodes"]["a"]["state"] == "cancelled"
    updated = transition(state, root, "revise", {})
    assert updated["queue_history"] == state["queue_history"]
    second = store.publish(root, [node("b", "dev")], expected_revision=state["revision"])
    assert second["id"] != first["id"]


def test_retire_never_discards_a_claim_after_restart(queue):
    store, governance, tasks, root = queue
    graph = store.publish(root, [node("a", "dev")], expected_revision=0)
    claim = store.claim(root)
    reopened = ProjectWorkQueueStore(governance.storage_location)
    with pytest.raises(QueueError):
        reopened.retire(root)
    assert reopened.claim(root) is None
    assert tasks.get(graph["nodes"]["a"]["task_id"]).state == "ready"
    assert reopened.read(root)["nodes"]["a"]["reservation_id"] == claim["reservation_id"]


def test_expired_budget_blocks_new_claims(queue):
    store, governance, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    state = governance.get_for_session(root)
    state["timing"] = {"deadline_at": 1}
    state["revision"] += 1
    governance.save(state, expected_revision=1)
    assert store.claim(root) is None
    assert store.read(root)["blocked_reason"] == "project_deadline_expired"


def test_stale_launch_is_quarantined_without_replay(queue, monkeypatch):
    store, governance, _, root = queue
    store.publish(root, [node("a", "dev")], expected_revision=0)
    claim = store.claim(root)
    store.begin(root, claim["reservation_id"])
    monkeypatch.setattr(
        "omnigent.stores.project_work_queue.time.time", lambda: claim["claimed_at"] + 301
    )
    reopened = ProjectWorkQueueStore(governance.storage_location)
    graph = reopened.observe(root)
    assert graph["nodes"]["a"]["state"] == "uncertain"
    assert reopened.claim(root) is None
    with pytest.raises(QueueError):
        reopened.begin(root, claim["reservation_id"])
