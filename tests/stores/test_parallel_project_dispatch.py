"""Dispatch compatibility keeps ownership and legacy snapshot barriers."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from omnigent.orchestration.project_governance import GovernanceError, transition
from omnigent.stores.project_governance_store import GovernanceConflict, ProjectGovernanceStore
from tests.orchestration.test_project_governance import council_bound, publish_graph, state


def test_sixty_independent_workers_reserve_with_one_snapshot(tmp_path):
    snapshot = state()
    worker = snapshot["members"].pop()
    for i in range(60):
        snapshot["members"].append({**worker, "id": f"w{i}", "scope": f"src/w{i}"})
    snapshot["phase"] = "ready"
    snapshot["limits"] = {"max_active": 60, "max_dispatches": 60, "max_per_account": 60}
    # Sixty independent workers need the plan that says they are independent;
    # a writer is only seated inside a published graph.
    publish_graph(
        snapshot,
        [
            {
                "id": f"w{i}",
                "member_id": f"w{i}",
                "input": "work",
                "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            }
            for i in range(60)
        ],
    )
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'sixty.db'}")
    store.create(snapshot)

    def reserve(i):
        return store.dispatch_member(
            "root",
            "reserve",
            {"member_id": f"w{i}", "reservation_id": f"r{i}"},
            expected_revision=0,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(reserve, range(60)))
    final = store.get_for_session("root")
    assert final["revision"] == len(final["reservations"]) == 60


@pytest.mark.parametrize("change", ["legacy", "target_released", "phase", "actor_binding"])
def test_old_snapshot_cannot_authorize_changed_dispatch(tmp_path, change):
    snapshot = council_bound()
    snapshot["phase"] = "ready"
    baseline = snapshot["revision"]
    if change == "legacy":
        snapshot["_write_versions"].pop("dispatch_barrier", None)
        snapshot = transition(snapshot, "s-product", "remember", {"text": "unrelated"})
    elif change == "target_released":
        snapshot = transition(
            snapshot, "root", "reserve", {"member_id": "dev", "reservation_id": "old"}
        )
        snapshot = transition(snapshot, "root", "release", {"reservation_id": "old"})
    elif change == "actor_binding":
        snapshot = transition(
            snapshot, "root", "reserve", {"member_id": "technical", "reservation_id": "new"}
        )
        snapshot = transition(
            snapshot, "root", "bind", {"reservation_id": "new", "session_id": "new-technical"}
        )
    else:
        snapshot["revision"] += 1
        snapshot["_write_versions"]["barrier"] = snapshot["revision"]
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'barrier.db'}")
    # Persist the valid revision history through the existing CAS contract.
    initial = deepcopy(snapshot)
    initial["revision"] = 0
    store.create(initial)
    for revision in range(1, snapshot["revision"] + 1):
        current = {**snapshot, "revision": revision}
        store.save(current, expected_revision=revision - 1)
    with pytest.raises((GovernanceConflict, GovernanceError)):
        store.dispatch_member(
            "s-technical",
            "reserve",
            {"member_id": "dev", "reservation_id": "next"},
            expected_revision=baseline,
        )
    assert "next" not in store.get_for_session("root")["reservations"]


def test_unknown_store_action_never_mutates(tmp_path):
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'invalid.db'}")
    store.create(state())
    with pytest.raises(GovernanceConflict):
        store.dispatch_member("root", "revise", {}, expected_revision=0)
    assert store.get_for_session("root")["revision"] == 0
