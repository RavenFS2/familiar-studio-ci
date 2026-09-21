"""Delivery graph identity, packets, and acceptance are one durable transaction."""

from uuid import uuid4

import pytest

from omnigent.orchestration.adaptive_delivery import packet_paths
from omnigent.orchestration.project_work_queue import QueueError
from omnigent.stores.project_governance_store import ProjectGovernanceStore
from omnigent.stores.project_work_queue import ProjectWorkQueueStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.orchestration.test_adaptive_delivery import proposal
from tests.orchestration.test_project_governance import state


@pytest.fixture
def delivery(tmp_path):
    uri = f"sqlite:///{tmp_path / 'delivery.db'}"
    governance = ProjectGovernanceStore(uri)
    snapshot = state()
    root = uuid4().hex
    snapshot.update(root_session_id=root, phase="ready")
    snapshot["members"][-1].update(id="writer", scope="src")
    snapshot["members"].append(
        {
            "id": "reviewer",
            "role": "worker",
            "scope": "",
            "provider_family": "anthropic",
            "route": "anthropic",
            "account_key": "anthropic",
            "charter": "Independent review",
            "supervisor_id": "technical",
            "session_id": None,
            "memory": [],
        }
    )
    governance.create(snapshot)
    return ProjectWorkQueueStore(uri), governance, SqlAlchemyTaskStore(uri), root


def publish(store, root):
    p = proposal()
    return store.publish(root, p["nodes"], contract=p["contract"], expected_revision=0)


PROTOCOL = {
    "repository": "git@github.com:acme/shop.git",
    "branch": "main",
    "domain": "shop.example.com",
    "deploy_command": "make deploy",
    "status_command": "systemctl status shop",
    "logs_command": "journalctl -u shop -n 200",
    "rollback_command": "make rollback",
    "staging": "available",
    "acceptance_scenario": "GET /health returns 200.",
    "infrastructure_owner": "ops@acme.example",
}


def test_a_production_delivery_needs_the_protocol_on_the_passport(delivery):
    """The missing deploy command used to surface at the end of the project."""
    store, governance, _tasks, root = delivery
    published = proposal()
    published["contract"]["environment"] = "production cluster eu-west"
    with pytest.raises(QueueError, match="delivery protocol"):
        store.publish(
            root, published["nodes"], contract=published["contract"], expected_revision=0
        )
    state = governance.get_for_session(root)
    state["passport"]["delivery_protocol"] = PROTOCOL
    state["revision"] += 1
    governance.save(state, expected_revision=0)
    graph = store.publish(
        root, published["nodes"], contract=published["contract"], expected_revision=1
    )
    assert graph["nodes"]


def test_a_non_production_delivery_still_publishes_without_a_protocol(delivery):
    store, _governance, _tasks, root = delivery
    published = proposal()
    assert store.publish(
        root, published["nodes"], contract=published["contract"], expected_revision=0
    )["nodes"]


def test_uncertain_writer_keeps_global_scope_across_all_cleanup_paths(delivery):
    import time

    from omnigent.orchestration.project_governance import transition
    from omnigent.stores.admission_store import AdmissionConflict, AdmissionStore

    store, governance, _, root = delivery
    publish(store, root)
    claim = store.claim(root)
    child = uuid4().hex
    before = governance.get_for_session(root)
    governance.save(
        transition(
            before, root, "bind", {"reservation_id": claim["reservation_id"], "session_id": child}
        ),
        expected_revision=before["revision"],
    )
    admission = AdmissionStore(governance.storage_location)
    lease = uuid4().hex
    host = uuid4().hex
    params = dict(  # noqa: C408 - shared admission fixture
        actor_session_id=root,
        agent_name="writer",
        provider_family="openai",
        provider_account="fixture",
        workspace="C:/project/src",
        project_id=None,
        runner_id="fixture",
        host_id=host,
        provider_limit=10,
        host_limit=10,
    )
    admission.acquire(reservation_id=lease, seat_id="writer-one", **params)
    admission.bind(lease, child_session_id=child, actor_session_id=root)
    assert admission.release(lease, reason="child ended").status == "bound"
    assert admission.release_by_child(child, reason="child ended") == 0
    assert admission.reconcile_terminal_children({child: "idle"}) == 0
    assert admission.reconcile_host(host, live_runner_ids=set()).released == 0
    later = int(time.time()) + 100000
    assert admission.reconcile_expired(now=later) == 0
    with pytest.raises(AdmissionConflict):
        admission.acquire(reservation_id=uuid4().hex, seat_id="writer-two", now=later, **params)


def test_v2_publication_freezes_parent_and_packets_before_dispatch(delivery):
    store, governance, tasks, root = delivery
    graph = publish(store, root)
    parent = tasks.get(graph["parent_task_id"])
    node = graph["nodes"]["calc"]
    assert parent.state == "running" and parent.conversation_id == root
    assert tasks.get(node["task_id"]).parent_task_id == parent.id
    assert node["packet"]["task_id"] == node["task_id"]
    assert graph["started_at"] > 0
    reopened = ProjectWorkQueueStore(governance.storage_location)
    assert reopened.read(root) == graph


def test_new_project_cannot_downgrade_to_legacy_queue(delivery):
    store, governance, _, root = delivery
    state = governance.get_for_session(root)
    state["delivery_protocol"] = 2
    state["revision"] += 1
    governance.save(state, expected_revision=0)
    with pytest.raises(QueueError, match="Outcome Contract"):
        store.publish(root, proposal()["nodes"], expected_revision=1)


def test_graph_proposal_is_visible_without_mutating_tasks_and_can_be_rejected(delivery):
    store, governance, tasks, root = delivery
    graph = publish(store, root)
    p = proposal()
    p["contract"]["version"] = 2
    p["nodes"][0]["priority"] = 5
    with pytest.raises(QueueError, match="Pause"):
        store.propose(root, p["contract"], p["nodes"], expected_revision=1)
    store.pause(root, True)
    before_tasks = [t.id for t in tasks.list_tasks()]
    diff = store.propose(
        root,
        p["contract"],
        p["nodes"],
        expected_revision=governance.get_for_session(root)["revision"],
    )
    assert diff["changes"][0]["after"]["priority"] == 5
    assert store.read(root)["nodes"]["calc"]["packet"] == graph["nodes"]["calc"]["packet"]
    assert [t.id for t in tasks.list_tasks()] == before_tasks
    assert governance.get_for_session(root)["delivery_proposal"] == diff
    store.reject_proposal(root, expected_revision=governance.get_for_session(root)["revision"])
    assert "delivery_proposal" not in governance.get_for_session(root)
    assert (
        governance.get_for_session(root)["delivery_proposal_history"][-1]["status"] == "rejected"
    )


def test_invalid_v2_rolls_back_parent_and_all_child_tasks(delivery):
    store, governance, tasks, root = delivery
    p = proposal()
    p["nodes"][0]["delivery"]["qa_member"] = "writer"
    with pytest.raises(QueueError):
        store.publish(root, p["nodes"], contract=p["contract"], expected_revision=0)
    assert tasks.list_tasks() == []
    assert governance.get_for_session(root)["revision"] == 0


def test_v2_cannot_publish_over_running_parent_or_duplicate_start(delivery):
    store, _, tasks, root = delivery
    parent = tasks.create(
        goal="Other",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    with pytest.raises(QueueError, match="running"):
        publish(store, root)
    assert len(tasks.list_tasks()) == 1


def test_packet_reaches_real_queue_assignment(delivery):
    from omnigent.orchestration.project_work_queue import queue_assignment

    store, _, _, root = delivery
    graph = publish(store, root)
    node = graph["nodes"]["calc"]
    assignment = queue_assignment(node)
    assert node["packet"]["digest"] in assignment
    assert node["task_id"] in assignment
    assert '"integration_owner":"writer"' in assignment


def test_scheduler_claim_persists_prediction_and_packet(delivery):
    store, governance, _, root = delivery
    publish(store, root)
    claim = store.claim(root)
    assert claim["canary"] is True
    saved = ProjectWorkQueueStore(governance.storage_location).read(root)
    assert saved["forecast"]["basis"] == "predicted"
    assert claim["packet"]["digest"] == saved["nodes"]["calc"]["packet"]["digest"]


def test_parent_cannot_close_before_integrated_product_acceptance(delivery):
    from omnigent.stores.task_store import TaskRefusal

    store, _, tasks, root = delivery
    graph = publish(store, root)
    tasks.transition(
        graph["nodes"]["calc"]["task_id"], "abandoned", terminal_reason="No execution"
    )
    tasks.record_check(graph["parent_task_id"], outcome="passed", provenance="agent_reported")
    with pytest.raises(TaskRefusal, match="delivery"):
        tasks.transition(graph["parent_task_id"], "succeeded", terminal_reason="claimed success")


def complete_writer(delivery):
    from omnigent.orchestration.project_governance import transition

    store, governance, tasks, root = delivery
    publish(store, root)
    claim = store.claim(root)
    before = governance.get_for_session(root)
    bound = transition(
        before,
        root,
        "bind",
        {"reservation_id": claim["reservation_id"], "session_id": uuid4().hex},
    )
    governance.save(bound, expected_revision=before["revision"])
    # Synthetic trusted runner observation in an isolated DB; never live evidence.
    tasks._append_check(
        claim["task_id"],
        outcome="passed",
        provenance="platform_observed",
        detail={
            "delivery": {
                "packet_digest": claim["packet"]["digest"],
                "clean": True,
                "revision": "b" * 40,
                "workspace": packet_paths(claim["packet"])["root"],
                "artifacts": [{"path": "src/calculator.py", "sha256": "c" * 64, "size_bytes": 10}],
            }
        },
        evidence=None,
        created_by=None,
        now=None,
    )
    tasks.transition(claim["task_id"], "succeeded", terminal_reason="Observed fixture")
    before = governance.get_for_session(root)
    governance.save(
        transition(before, root, "release", {"reservation_id": claim["reservation_id"]}),
        expected_revision=before["revision"],
    )
    return store.observe(root)


def test_observed_writer_is_only_candidate_and_creates_durable_review_packet(delivery):
    store, _, tasks, root = delivery
    graph = complete_writer(delivery)
    node = graph["nodes"]["calc"]
    assert node["state"] == "self_checked"
    assert node["candidate"]["revision"] == "b" * 40
    assert graph["accepted_milestones"] == []
    gates = list(graph["gate_tasks"].values())
    assert len(gates) == 1
    assert gates[0]["packet"]["role"] == "reviewer"
    assert tasks.get(gates[0]["task_id"]).state == "ready"
    assert store.claim(root)["task_id"] == gates[0]["task_id"]


def complete_gate(delivery, *, role, release=True):
    from omnigent.orchestration.project_governance import transition

    store, governance, tasks, root = delivery
    claim = store.claim(root)
    assert claim["role"] == role
    before = governance.get_for_session(root)
    child = uuid4().hex
    bound = transition(
        before, root, "bind", {"reservation_id": claim["reservation_id"], "session_id": child}
    )
    governance.save(bound, expected_revision=before["revision"])
    tasks._append_check(
        claim["task_id"],
        outcome="passed",
        provenance="platform_observed",
        detail={
            "delivery": {
                "packet_digest": claim["packet"]["digest"],
                "clean": True,
                "reconciliation": role == "reconciler",
                "revision": "b" * 40,
                "workspace": packet_paths(claim["packet"])["root"],
                "artifacts": [{"path": "src/calculator.py", "sha256": "c" * 64, "size_bytes": 10}],
                "quality_checks": {
                    "product": {"outcome": "passed", "provenance": "platform_observed"}
                },
            }
        },
        evidence=None,
        created_by=None,
        now=None,
    )
    tasks.transition(claim["task_id"], "succeeded", terminal_reason="Observed gate fixture")
    if not release:
        return child
    before = governance.get_for_session(root)
    governance.save(
        transition(before, root, "release", {"reservation_id": claim["reservation_id"]}),
        expected_revision=before["revision"],
    )
    store.observe(root)
    return child


def test_reviewer_can_record_verdict_before_ending_its_own_dispatch(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer", release=False)
    graph = store.submit_review(root, child, "calc", verdict="passed", findings=[])
    assert graph["nodes"]["calc"]["state"] == "integration_queued"
    assert graph["gate_tasks"]["calc:reviewer:reviewer"]["task_state"] == "succeeded"


def test_pause_stops_already_created_review_tasks(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    store.pause(root, True)
    assert store.claim(root) is None


def test_repair_preserves_old_terminal_task_and_immutable_packet(delivery):
    store, governance, tasks, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer")
    graph = store.submit_review(
        root,
        child,
        "calc",
        verdict="rejected",
        findings=[{"kind": "objective", "text": "Wrong sum", "evidence": "observed test"}],
    )
    old = graph["nodes"]["calc"]
    store.pause(root, True)
    repaired = store.repair(
        root,
        "calc",
        "Fix the observed sum failure",
        expected_revision=governance.get_for_session(root)["revision"],
    )
    assert repaired["nodes"]["calc"]["task_id"] != old["task_id"]
    assert tasks.get(old["task_id"]).state == "succeeded"
    assert any(n.get("packet") == old["packet"] for n in repaired["task_history"])
    assert repaired["repair_lineages"]["calc"]["repair_attempts"] == 1
    assert repaired["paused"]


def test_review_submission_is_bound_and_creates_ordered_integration_gate(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer")
    graph = store.submit_review(root, child, "calc", verdict="passed", findings=[])
    assert graph["nodes"]["calc"]["state"] == "integration_queued"
    assert len(graph["integration_queue"]) == 1
    assert graph["accepted_milestones"] == []
    with pytest.raises(QueueError, match="already"):
        store.submit_review(root, child, "calc", verdict="passed", findings=[])


def test_foreign_review_submission_cannot_unlock_integration(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    with pytest.raises(QueueError):
        store.submit_review(root, root, "calc", verdict="passed", findings=[])


def test_rejection_preserves_dissent_and_does_not_integrate(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer")
    graph = store.submit_review(
        root,
        child,
        "calc",
        verdict="rejected",
        findings=[{"kind": "objective", "text": "Wrong output", "evidence": "fixture/check"}],
    )
    assert graph["nodes"]["calc"]["state"] == "rejected"
    assert graph["integration_queue"] == []
    assert graph["repair_lineages"]["calc"]["cycles"] == 1


def test_full_observed_gate_sequence_accepts_only_after_promotion(delivery):
    store, _, _, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer")
    store.submit_review(root, child, "calc", verdict="passed", findings=[])
    complete_gate(delivery, role="integrator")
    graph = store.read(root)
    assert graph["nodes"]["calc"]["state"] == "integrated"
    assert graph["accepted_milestones"] == []
    complete_gate(delivery, role="qa")
    assert store.read(root)["accepted_milestones"] == []
    complete_gate(delivery, role="promoter")
    graph = store.read(root)
    assert graph["accepted_milestones"] == ["runnable"]
    assert graph["nodes"]["calc"]["state"] == "accepted"
    assert graph["accepted_digest"] == "b" * 40
    assert graph["observations"][0]["accepted"] is True


def test_revision_preserves_parent_tar_and_archived_packets(delivery):
    store, governance, tasks, root = delivery
    old = publish(store, root)
    store.pause(root, True)
    store.retire(root)
    p = proposal()
    p["contract"]["version"] = 2
    new = store.publish(
        root,
        p["nodes"],
        contract=p["contract"],
        expected_revision=governance.get_for_session(root)["revision"],
    )
    assert new["parent_task_id"] == old["parent_task_id"]
    assert new["started_at"] == old["started_at"]
    assert new["contract"]["version"] == 2
    assert new["nodes"]["calc"]["task_id"] != old["nodes"]["calc"]["task_id"]
    assert tasks.get(old["nodes"]["calc"]["task_id"]).state == "abandoned"
    assert store.read(root, old["id"])["nodes"]["calc"]["packet"] == old["nodes"]["calc"]["packet"]


def test_revision_cannot_lower_mandatory_quality(delivery):
    store, governance, _, root = delivery
    publish(store, root)
    store.pause(root, True)
    store.retire(root)
    p = proposal()
    p["contract"]["version"] = 2
    p["contract"]["quality_floor"][0]["check"]["spec"]["command"] = "echo fake"
    with pytest.raises(QueueError, match="quality floor"):
        store.publish(
            root,
            p["nodes"],
            contract=p["contract"],
            expected_revision=governance.get_for_session(root)["revision"],
        )


def test_reconciliation_requires_terminal_original_and_never_accepts_it(delivery):
    from omnigent.orchestration.project_governance import transition
    from omnigent.stores.admission_store import AdmissionStore

    store, governance, tasks, root = delivery
    publish(store, root)
    claim = store.claim(root)
    before = governance.get_for_session(root)
    child = uuid4().hex
    governance.save(
        transition(
            before,
            root,
            "bind",
            {
                "reservation_id": claim["reservation_id"],
                "session_id": child,
            },
        ),
        expected_revision=before["revision"],
    )
    store.pause(root, True)
    with pytest.raises(QueueError):
        store.reconcile(
            root, "calc", expected_revision=governance.get_for_session(root)["revision"]
        )
    before = governance.get_for_session(root)
    governance.save(
        transition(
            before,
            root,
            "release",
            {
                "reservation_id": claim["reservation_id"],
            },
        ),
        expected_revision=before["revision"],
    )
    store.observe(root)
    assert tasks.get(claim["task_id"]).state == "abandoned"
    admission = AdmissionStore(governance.storage_location)
    lease = uuid4().hex
    admission.acquire(
        reservation_id=lease,
        actor_session_id=root,
        seat_id="reconcile-fixture",
        agent_name="writer",
        provider_family="openai",
        provider_account="fixture",
        workspace="C:/project/src",
        project_id=None,
        runner_id="fixture",
        host_id=uuid4().hex,
        provider_limit=10,
        host_limit=10,
    )
    admission.bind(lease, child_session_id=child, actor_session_id=root)
    assert admission.release(lease, reason="test unresolved").status == "bound"
    graph = store.reconcile(
        root, "calc", expected_revision=governance.get_for_session(root)["revision"]
    )
    assert graph["paused"] and graph["accepted_milestones"] == []
    store.pause(root, False)
    complete_gate(delivery, role="reconciler")
    graph = store.read(root)
    assert graph["paused"] and graph["accepted_milestones"] == []
    assert graph["reconciled_revision"] == "b" * 40
    assert graph["nodes"]["calc"]["resolution"]["check_id"]
    assert admission.get(lease).status == "released"
    assert tasks.get(claim["task_id"]).state == "abandoned"


def test_failed_product_check_requires_new_owner_task_and_fresh_review(delivery):
    from omnigent.orchestration.project_governance import transition

    store, governance, tasks, root = delivery
    complete_writer(delivery)
    child = complete_gate(delivery, role="reviewer")
    store.submit_review(root, child, "calc", verdict="passed", findings=[])
    complete_gate(delivery, role="integrator")
    qa = store.claim(root)
    assert qa["role"] == "qa"
    before = governance.get_for_session(root)
    governance.save(
        transition(
            before,
            root,
            "bind",
            {
                "reservation_id": qa["reservation_id"],
                "session_id": uuid4().hex,
            },
        ),
        expected_revision=before["revision"],
    )
    before = governance.get_for_session(root)
    governance.save(
        transition(
            before,
            root,
            "release",
            {
                "reservation_id": qa["reservation_id"],
            },
        ),
        expected_revision=before["revision"],
    )
    failed = store.observe(root)
    old_task = failed["nodes"]["calc"]["task_id"]
    assert failed["paused"]
    store.integration_repair(
        root, "calc", expected_revision=governance.get_for_session(root)["revision"]
    )
    store.pause(root, False)
    complete_gate(delivery, role="integration_repair")
    graph = store.read(root)
    assert graph["nodes"]["calc"]["task_id"] != old_task
    assert graph["nodes"]["calc"]["state"] == "self_checked"
    assert graph["nodes"]["calc"]["reviews"] == {}
    assert graph["accepted_milestones"] == []
    assert tasks.get(graph["gate_tasks"]["calc:reviewer:reviewer"]["task_id"]).state == "ready"
