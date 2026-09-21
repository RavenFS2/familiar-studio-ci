"""The existing governance HTTP consumer owns queue authority."""

from uuid import uuid4

from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.orchestration.test_project_work_queue import node
from tests.server.routes.test_project_governance import conversation, send, start_payload
from tests.server.routes.test_project_governance import harness as governance_harness

harness = governance_harness


def test_queue_publish_creates_tasks_through_authorized_http(harness):
    client, governance, conversations = harness
    root = uuid4().hex
    conversations[root] = conversation(root, labels={})
    assert send(client, root, "start", start_payload(), 0).status_code == 200
    state = governance.get_for_session(root)
    assert state.pop("delivery_protocol") == 2  # Exercise an existing v1 graph after upgrade.
    state["phase"] = "ready"
    state["revision"] += 1
    governance.save(state, expected_revision=0)
    tasks = SqlAlchemyTaskStore(governance.storage_location)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    response = send(client, root, "queue_publish", {"nodes": [node("api", "backend")]}, 1)
    assert response.status_code == 200, response.text
    graph = response.json()["queue"]
    task = tasks.get(graph["nodes"]["api"]["task_id"])
    assert task.parent_task_id == parent.id
    assert send(client, root, "queue_read", {}, 0).json()["queue"] == graph
    claim = send(client, root, "queue_claim", {}, 0)
    assert claim.status_code == 200, claim.text
    assert claim.json()["claim"]["task_id"] == task.id


def test_queue_read_marks_the_nodes_an_open_decision_blocks(harness):
    client, governance, conversations = harness
    root = uuid4().hex
    conversations[root] = conversation(root, labels={})
    assert send(client, root, "start", start_payload(), 0).status_code == 200
    state = governance.get_for_session(root)
    state.pop("delivery_protocol")
    state["phase"] = "ready"
    state["revision"] += 1
    governance.save(state, expected_revision=0)
    tasks = SqlAlchemyTaskStore(governance.storage_location)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    published = send(client, root, "queue_publish", {"nodes": [node("api", "backend")]}, 1)
    assert published.status_code == 200, published.text
    revision = governance.get_for_session(root)["revision"]
    opened = send(
        client,
        root,
        "decision_open",
        {"question": "Which provider?", "responsible": "user", "blocks": ["api"]},
        revision,
    )
    assert opened.status_code == 200, opened.text
    nodes = send(client, root, "queue_read", {}, 0).json()["queue"]["nodes"]
    assert nodes["api"]["blocked_by_decision"] == "decision-1"
    # The claim path must not hand out a blocked node either.
    assert send(client, root, "queue_claim", {}, 0).json()["claim"] is None
    answered = send(
        client,
        root,
        "decision_answer",
        {"decision_id": "decision-1", "answer": "Stripe"},
        governance.get_for_session(root)["revision"],
    )
    assert answered.status_code == 200, answered.text
    nodes = send(client, root, "queue_read", {}, 0).json()["queue"]["nodes"]
    assert "blocked_by_decision" not in nodes["api"]
    assert send(client, root, "queue_claim", {}, 0).json()["claim"] is not None


def test_unmanaged_child_cannot_publish_a_queue(harness):
    client, _, _ = harness
    client.app.state.conversation_store.get_conversation("child").labels = {}
    client.app.state.conversation_store.get_conversation("root").labels = {}
    response = send(client, "child", "queue_publish", {"nodes": [node("a", "backend")]}, 0)
    assert response.status_code == 403


def test_execution_context_rechecks_emergency_stop_before_platform_effects(harness):
    client, _, conversations = harness
    conversations["root"].labels = {}
    assert send(client, "root", "start", start_payload(), 0).status_code == 200
    conversations["root"].labels["omnigent.emergency_stop"] = "stopped"
    result = send(client, "root", "queue_execution_context", {"task_id": uuid4().hex}, 0)
    assert result.status_code == 409
    assert result.json()["detail"] == "Project is stopped"
