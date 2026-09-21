"""One stop frees everything the stopped session held (remediation item 2).

In the early WHOCPA run the stop killed the runner and left the seat, the
project reservation and the queue node held by a session that no longer
existed, so the project could neither admit a replacement nor retire its
queue. These tests pin the release and its honesty: a killed node becomes
``uncertain`` (never "done", never replayable), a seat already bound to a
child is left to that child's own stop, and a repeated stop releases
nothing twice.
"""

from __future__ import annotations

import pytest

from omnigent.server.emergency_stop_resources import (
    UNCERTAIN_NODE_REASON,
    release_stopped_session_resources,
)
from omnigent.stores.admission_store import AdmissionStore
from omnigent.stores.project_governance_store import ProjectGovernanceStore

_ACTOR = "10000000000000000000000000000001"
_ROOT = "10000000000000000000000000000009"
_DEAD = "50000000000000000000000000000001"
_OTHER_SESSION = "50000000000000000000000000000002"
_UNLAUNCHED = "60000000000000000000000000000001"
_LAUNCHED = "60000000000000000000000000000002"
_FOREIGN = "60000000000000000000000000000003"
_OWN_SEAT = "60000000000000000000000000000004"
_CHILD = "30000000000000000000000000000001"


def _acquire(store: AdmissionStore, reservation_id: str, **overrides: object):
    values: dict[str, object] = {
        "reservation_id": reservation_id,
        "actor_session_id": _ACTOR,
        "seat_id": reservation_id,
        "agent_name": "worker",
        "provider_family": "openai",
        "provider_account": "subscription:openai",
        "workspace": rf"C:\repo\{reservation_id}",
        "project_id": None,
        "runner_id": "runner-a",
        "host_id": "20000000000000000000000000000001",
        "now": 1_000,
    }
    values.update(overrides)
    return store.acquire(**values)


class _Store:
    """The only thing the release needs from a conversation store."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location


def _governance_state(*, bound_session: str) -> dict:
    return {
        "root_session_id": _ROOT,
        "revision": 0,
        "members": [{"id": "backend", "session_id": bound_session}],
        "reservations": {
            "res-live": {
                "member_id": "backend",
                "actor_session_id": _ROOT,
                "status": "bound",
                "session_id": bound_session,
            },
            "res-other": {
                "member_id": "frontend",
                "actor_session_id": _ROOT,
                "status": "bound",
                "session_id": _OTHER_SESSION,
            },
            "res-done": {
                "member_id": "backend",
                "actor_session_id": _ROOT,
                "status": "released",
                "session_id": bound_session,
            },
        },
        "work_queue": {
            "id": "q1",
            "version": 1,
            "paused": False,
            "nodes": {
                "n1": {
                    "id": "n1",
                    "member_id": "backend",
                    "state": "running",
                    "session_id": bound_session,
                    "task_id": "t1",
                    "reservation_id": "res-live",
                    "depends_on": [],
                    "priority": 0,
                },
                "n2": {
                    "id": "n2",
                    "member_id": "frontend",
                    "state": "queued",
                    "task_id": "t2",
                    "depends_on": [],
                    "priority": 0,
                },
            },
        },
    }


def test_release_by_actor_frees_only_unlaunched_seats(tmp_path) -> None:
    """A seat claimed for a child that was never created has no child to
    release it by; a seat already bound to one is left to that child's stop."""
    store = AdmissionStore(f"sqlite:///{tmp_path / 'admission.db'}")
    _acquire(store, _UNLAUNCHED)
    _acquire(store, _LAUNCHED)
    store.bind(_LAUNCHED, child_session_id=_CHILD, actor_session_id=_ACTOR, now=1_010)
    _acquire(store, _FOREIGN, actor_session_id="40000000000000000000000000000001")

    assert store.release_by_actor(_ACTOR, reason="emergency_stop", now=1_020) == 1
    assert store.get(_UNLAUNCHED).status == "released"
    assert store.get(_UNLAUNCHED).release_reason == "emergency_stop"
    assert store.get(_LAUNCHED).status != "released"
    assert store.get(_FOREIGN).status != "released"

    # Idempotent: a retried stop releases nothing a second time.
    assert store.release_by_actor(_ACTOR, reason="emergency_stop", now=1_030) == 0


def test_release_session_reservations_frees_the_seat_and_marks_the_node_uncertain(
    tmp_path,
) -> None:
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'governance.db'}")
    store.create(_governance_state(bound_session=_DEAD))

    released = store.release_session_reservations(
        _DEAD, reason="emergency_stop", node_reason=UNCERTAIN_NODE_REASON
    )
    assert released == {"reservations": 1, "nodes": 1}

    state = store.get_for_session(_ROOT)
    assert state["reservations"]["res-live"]["status"] == "released"
    assert state["reservations"]["res-live"]["release_outcome"] == "emergency_stop"
    # Another member's live seat and an already-released one are untouched.
    assert state["reservations"]["res-other"]["status"] == "bound"
    assert state["reservations"]["res-done"].get("release_outcome") is None
    node = state["work_queue"]["nodes"]["n1"]
    assert node["state"] == "uncertain", "a killed worker's node is never 'done'"
    assert node["reason"] == UNCERTAIN_NODE_REASON
    assert state["work_queue"]["nodes"]["n2"]["state"] == "queued"


def test_releasing_twice_reports_nothing_the_second_time(tmp_path) -> None:
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'twice.db'}")
    store.create(_governance_state(bound_session=_DEAD))
    first = store.release_session_reservations(
        _DEAD, reason="emergency_stop", node_reason=UNCERTAIN_NODE_REASON
    )
    revision = store.get_for_session(_ROOT)["revision"]
    second = store.release_session_reservations(
        _DEAD, reason="emergency_stop", node_reason=UNCERTAIN_NODE_REASON
    )
    assert first["reservations"] == 1 and second == {"reservations": 0, "nodes": 0}
    assert store.get_for_session(_ROOT)["revision"] == revision, "no empty revision is burned"


def test_a_session_outside_any_project_releases_nothing(tmp_path) -> None:
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'none.db'}")
    assert store.release_session_reservations(
        "solo", reason="emergency_stop", node_reason=UNCERTAIN_NODE_REASON
    ) == {"reservations": 0, "nodes": 0}


async def test_the_stop_seam_releases_admission_and_governance_together(tmp_path) -> None:
    """The one entry point the emergency-stop executor calls covers both
    stores, so a stop cannot free half of what the session held."""
    uri = f"sqlite:///{tmp_path / 'both.db'}"
    admission = AdmissionStore(uri)
    _acquire(admission, _UNLAUNCHED)
    _acquire(admission, _OWN_SEAT)
    admission.bind(_OWN_SEAT, child_session_id=_DEAD, actor_session_id=_ACTOR, now=1_010)
    ProjectGovernanceStore(uri).create(_governance_state(bound_session=_DEAD))

    released = await release_stopped_session_resources(_Store(uri), _DEAD)

    assert released.admission_as_child == 1
    assert released.admission_as_actor == 0, "the dead session claimed no seats of its own"
    assert released.governance_reservations == 1
    assert released.uncertain_nodes == 1
    assert released.total == 3
    assert admission.get(_OWN_SEAT).status == "released"


async def test_a_store_without_a_storage_location_is_a_no_op() -> None:
    """Custom deployments hold no admission or governance rows; the stop must
    not fail because of that."""

    class _Bare:
        pass

    released = await release_stopped_session_resources(_Bare(), "any")
    assert released.total == 0


def test_the_stop_executor_calls_the_release() -> None:
    """Wiring guard: the release belongs inside the stop barrier, next to task
    reconciliation — not in a follow-up loop that a crash can skip."""
    import inspect

    from omnigent.server.routes.sessions import routes_core

    source = inspect.getsource(routes_core.register_core_routes)
    stop_body = source.split("async def _emergency_stop_one", 1)[1].split("async def", 1)[0]
    assert "release_stopped_session_resources" in stop_body
    assert stop_body.index("reconcile_stopped_session_tasks") < stop_body.index(
        "await release_stopped_session_resources"
    )


@pytest.mark.parametrize("failure", [RuntimeError("store down"), KeyError("gone")])
async def test_a_failed_release_propagates_so_the_stop_is_not_reported_complete(
    tmp_path, monkeypatch, failure
) -> None:
    """The executor records the member as failed and latches ``retry:``; a stop
    that silently kept a seat is the defect this item exists to close."""
    uri = f"sqlite:///{tmp_path / 'boom.db'}"

    def explode(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(AdmissionStore, "release_by_child", explode)
    with pytest.raises(type(failure)):
        await release_stopped_session_resources(_Store(uri), _DEAD)
