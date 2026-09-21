"""Two writers in one directory are a defect in the plan, not a race to lose."""

import pytest

from omnigent.orchestration.scope_parallelism import (
    MALFORMED_SCOPE_INPUT,
    SCOPES_OVERLAP_IN_PARALLEL,
    capacity,
    disjoint_scope_verdict,
    scopes_overlap,
)


def node(key, member, scope, dependencies=()):
    return {
        "id": key,
        "member_id": member,
        "scope": scope,
        "depends_on": list(dependencies),
        "state": "queued",
    }


def plan(*nodes):
    return {item["id"]: item for item in nodes}


@pytest.mark.parametrize(
    ("left", "right", "overlaps"),
    [
        ("src", "src", True),
        ("src", "src/api", True),
        ("src/api", "src", True),
        ("src", "srcfoo", False),
        ("src/api", "src/ui", False),
        (".", "src", True),
        ("src", ".", True),
        (".", ".", True),
        ("", "src", False),
        ("src", "", False),
        ("", "", False),
        ("SRC/Backend", "src/backend", True),
    ],
)
def test_scope_overlap_contract(left, right, overlaps):
    assert scopes_overlap(left, right) is overlaps


def test_independent_nodes_on_one_directory_are_refused_by_name():
    ok, pairs, codes = disjoint_scope_verdict(
        plan(node("api", "backend", "src"), node("ui", "frontend", "src/api"))
    )
    assert ok is False
    assert codes == (SCOPES_OVERLAP_IN_PARALLEL,)
    assert pairs == (("api", "ui"),)


def test_a_dependency_between_them_makes_the_overlap_safe():
    ok, pairs, codes = disjoint_scope_verdict(
        plan(node("api", "backend", "src"), node("ui", "frontend", "src", ["api"]))
    )
    assert (ok, pairs, codes) == (True, (), ())


def test_a_transitive_dependency_also_orders_them():
    ok, _pairs, _codes = disjoint_scope_verdict(
        plan(
            node("api", "backend", "src"),
            node("review", "reviewer", "", ["api"]),
            node("ui", "frontend", "src", ["review"]),
        )
    )
    assert ok is True


def test_one_member_never_runs_two_of_its_own_nodes_at_once():
    """The scheduler already serialises a member; its own scopes cannot collide."""
    ok, _pairs, _codes = disjoint_scope_verdict(
        plan(node("a", "backend", "src"), node("b", "backend", "src"))
    )
    assert ok is True


def test_read_only_nodes_neither_block_nor_are_blocked():
    ok, _pairs, _codes = disjoint_scope_verdict(
        plan(node("a", "backend", "src"), node("review", "reviewer", ""))
    )
    assert ok is True


def test_a_project_wide_node_collides_with_every_concurrent_writer():
    ok, pairs, _codes = disjoint_scope_verdict(
        plan(node("integrate", "integrator", "."), node("api", "backend", "src"))
    )
    assert ok is False
    assert pairs == (("api", "integrate"),)


def test_every_colliding_pair_is_named_once_and_sorted():
    ok, pairs, _codes = disjoint_scope_verdict(
        plan(
            node("a", "m1", "src"),
            node("b", "m2", "src"),
            node("c", "m3", "src"),
        )
    )
    assert ok is False
    assert pairs == (("a", "b"), ("a", "c"), ("b", "c"))


@pytest.mark.parametrize(
    "nodes",
    [
        None,
        {"a": {"member_id": "m", "depends_on": [], "scope": 4}},
        {"a": {"member_id": "m", "depends_on": ["ghost"], "scope": "src"}},
        {"a": {"depends_on": [], "scope": "src"}},
        {"a": {"member_id": "m", "depends_on": "b", "scope": "src"}},
    ],
)
def test_malformed_plans_fail_closed(nodes):
    ok, pairs, codes = disjoint_scope_verdict(nodes)
    assert ok is False
    assert codes == (MALFORMED_SCOPE_INPUT,)
    assert pairs == ()


# ── Capacity ──


def state(**overrides):
    base = {
        "members": [
            {"id": "backend", "role": "worker", "scope": "src"},
            {"id": "frontend", "role": "worker", "scope": "ui"},
            {"id": "reviewer", "role": "worker", "scope": ""},
        ],
        "limits": {"max_active": 2, "max_dispatches": 10, "max_per_account": 2},
        "reservations": {},
    }
    base.update(overrides)
    return base


def test_capacity_reports_who_is_busy_and_how_many_slots_remain():
    graph = {
        "nodes": {
            **plan(node("a", "backend", "src")),
            "b": {**node("b", "frontend", "ui"), "state": "running"},
        },
        "plan_shape": {"structural_width": 2},
    }
    assert capacity(state(), graph) == {
        "busy": ["frontend"],
        "free": ["backend", "reviewer"],
        "limit": 2,
        "plan_width": 2,
        "remaining": 1,
    }


def test_a_reserved_member_is_busy_even_without_a_queue_node():
    reservations = {
        "r1": {"member_id": "backend", "status": "bound"},
        "r2": {"member_id": "reviewer", "status": "released"},
    }
    result = capacity(state(reservations=reservations), None)
    assert result["busy"] == ["backend"]
    assert result["free"] == ["frontend", "reviewer"]
    assert result["plan_width"] is None
    assert result["remaining"] == 1


def test_capacity_never_reports_negative_remaining_slots():
    reservations = {
        member: {"member_id": member, "status": "bound"}
        for member in ("backend", "frontend", "reviewer")
    }
    result = capacity(state(reservations=reservations), None)
    assert result["remaining"] == 0
    assert result["free"] == []


def test_capacity_of_an_unreadable_state_is_empty_not_wrong():
    result = capacity({}, None)
    assert result == {"busy": [], "free": [], "limit": None, "plan_width": None, "remaining": 0}
