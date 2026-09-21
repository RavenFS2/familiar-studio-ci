"""Tests for the plan-parallelism kernel (FS-PLAN-WIDTH-01).

The drift guard at the bottom is the important one: this kernel's whole
claim is that ``scheduled_stages`` is what
``omnigent.orchestration.project_work_queue.ready_nodes`` will actually
do, so the two are replayed against each other rather than asserted to
agree in prose.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.plan_parallelism import (
    ACCEPTED,
    EFFECTIVE_WIDTH_BELOW_FLOOR,
    INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER,
    MALFORMED_PLAN_INPUT,
    PLAN_IS_A_CHAIN,
    REFUSED,
    ROSTER_TOO_NARROW_FOR_PLAN,
    PlanShapeError,
    assess_plan,
    measure_plan,
)


def node(member, *deps, priority=0):
    return {"member_id": member, "depends_on": list(deps), "priority": priority}


# ── The measured defect ────────────────────────────────────────────


def test_independent_nodes_on_one_member_are_refused():
    """Six independent nodes, one member: the shape that measured 2.72."""
    plan = {f"n{i}": node("writer") for i in range(6)}
    verdict = assess_plan(plan)
    assert verdict.outcome == REFUSED
    assert verdict.reason_codes == (INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER,)
    assert verdict.shape is not None
    assert verdict.shape.critical_path_stages == 1
    assert verdict.shape.scheduled_stages == 6
    assert verdict.shape.collapsed_stages == 5
    assert verdict.blocking_nodes == tuple(f"n{i}" for i in range(6))


def test_the_same_plan_spread_over_members_is_accepted():
    """The named fix actually fixes it: distinct members, one stage."""
    plan = {f"n{i}": node(f"w{i}") for i in range(6)}
    verdict = assess_plan(plan)
    assert verdict.outcome == ACCEPTED
    assert verdict.shape is not None
    assert verdict.shape.scheduled_stages == 1
    assert verdict.shape.effective_width == 6.0
    assert verdict.shape.collapsed_stages == 0


# ── Honest chains are not defects ──────────────────────────────────


def test_honest_chain_is_named_a_chain_not_a_collapse():
    plan = {
        "a": node("w1"),
        "b": node("w2", "a"),
        "c": node("w3", "b"),
        "d": node("w4", "c"),
    }
    verdict = assess_plan(plan)
    assert verdict.outcome == REFUSED
    assert verdict.reason_codes == (PLAN_IS_A_CHAIN,)
    assert verdict.blocking_nodes == ()
    assert "no assignment can run two of them at once" in verdict.detail


def test_small_plan_is_accepted_unjudged_but_still_measured():
    plan = {"a": node("w1"), "b": node("w2", "a")}
    verdict = assess_plan(plan)
    assert verdict.outcome == ACCEPTED
    assert verdict.reason_codes == ()
    assert verdict.shape is not None
    assert verdict.shape.scheduled_stages == 2


# ── Roster and floor ───────────────────────────────────────────────


def test_roster_narrower_than_plan_is_refused():
    plan = {f"n{i}": node(f"w{i}") for i in range(5)}
    verdict = assess_plan(plan, member_ids=["w0", "w1"])
    assert verdict.outcome == REFUSED
    assert ROSTER_TOO_NARROW_FOR_PLAN in verdict.reason_codes


def test_effective_width_below_floor_is_refused():
    # Two stages of two, then two dependent tails: width 1.5 < 2.0.
    plan = {
        "a": node("w1"),
        "b": node("w2"),
        "c": node("w1", "a"),
        "d": node("w2", "b"),
        "e": node("w1", "c"),
        "f": node("w2", "d"),
    }
    verdict = assess_plan(plan)
    assert verdict.shape is not None
    assert verdict.shape.effective_width == 2.0
    assert verdict.outcome == ACCEPTED
    stricter = assess_plan(plan, width_floor=2.5)
    assert stricter.outcome == REFUSED
    assert stricter.reason_codes == (EFFECTIVE_WIDTH_BELOW_FLOOR,)


def test_width_floor_below_one_is_a_caller_error():
    with pytest.raises(ValueError):
        assess_plan({"a": node("w1")}, width_floor=0.5)


# ── Fail closed on anything unmeasurable ───────────────────────────


@pytest.mark.parametrize(
    "plan",
    [
        "not a plan",
        {"a": {"depends_on": []}},
        {"a": {"member_id": "w1", "depends_on": "b"}},
        {"a": {"member_id": "w1", "depends_on": ["absent"]}},
        {
            "a": {"member_id": "w1", "depends_on": ["b"]},
            "b": {"member_id": "w2", "depends_on": ["a"]},
        },
        {"a": {"member_id": "w1", "depends_on": [], "priority": "high"}},
        [{"member_id": "w1"}],
    ],
)
def test_unmeasurable_plans_are_refused_alone(plan):
    verdict = assess_plan(plan)
    assert verdict.outcome == REFUSED
    assert verdict.reason_codes == (MALFORMED_PLAN_INPUT,)
    assert verdict.shape is None


def test_measure_plan_raises_where_assess_refuses():
    with pytest.raises(PlanShapeError):
        measure_plan({"a": {"member_id": "w1", "depends_on": ["b"]}})


def test_empty_plan_is_refused():
    assert assess_plan({}).reason_codes == (MALFORMED_PLAN_INPUT,)


# ── Shape of the answer ────────────────────────────────────────────


def test_list_and_mapping_forms_measure_identically():
    as_list = [
        {"id": "a", "member_id": "w1", "depends_on": [], "priority": 3},
        {"id": "b", "member_id": "w2", "depends_on": ["a"], "priority": 0},
        {"id": "c", "member_id": "w3", "depends_on": ["a"], "priority": 0},
        {"id": "d", "member_id": "w1", "depends_on": ["b", "c"], "priority": 0},
    ]
    as_map = {item["id"]: item for item in as_list}
    assert measure_plan(as_list) == measure_plan(as_map)


def test_reason_codes_follow_canonical_order():
    """Both truths are reported, and always in the declared order.

    Five independent nodes on one member, with a roster of exactly that
    member, is collapsed *and* under-staffed: reassignment alone cannot
    fix it, and the planner needs to hear both.
    """
    plan = {f"n{i}": node("writer") for i in range(5)}
    verdict = assess_plan(plan, member_ids=["writer"])
    assert verdict.reason_codes == (
        INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER,
        ROSTER_TOO_NARROW_FOR_PLAN,
    )
    wide = {f"n{i}": node(f"w{i}") for i in range(5)}
    narrow = assess_plan(wide, member_ids=["w0"])
    assert narrow.reason_codes == (ROSTER_TOO_NARROW_FOR_PLAN,)


def test_blocking_nodes_exclude_genuinely_dependent_peers():
    """A member reused down a chain is not a collapse."""
    plan = {
        "a": node("w1"),
        "b": node("w1", "a"),
        "c": node("w2"),
        "d": node("w2", "c"),
    }
    verdict = assess_plan(plan)
    assert verdict.shape is not None
    assert verdict.shape.scheduled_stages == 2
    assert verdict.shape.collapsed_stages == 0
    assert verdict.outcome == ACCEPTED


def test_verdict_detail_is_stable_for_a_plan():
    plan = {f"n{i}": node("writer") for i in range(4)}
    assert assess_plan(plan).detail == assess_plan(plan).detail


# ── Drift guard against the real scheduler ─────────────────────────


def _replay_with_ready_nodes(plan):
    """Drive the real ``ready_nodes`` to exhaustion and return its stages."""
    from omnigent.orchestration.project_work_queue import ready_nodes

    nodes = {
        key: {
            "id": key,
            "member_id": spec["member_id"],
            "depends_on": list(spec["depends_on"]),
            "priority": spec.get("priority", 0),
            "state": "queued",
        }
        # Insertion order fixed to the kernel's tie-break so the two
        # agree exactly rather than accidentally.
        for key, spec in sorted(plan.items(), key=lambda kv: (-kv[1].get("priority", 0), kv[0]))
    }
    graph = {"paused": False, "nodes": nodes}
    stages = []
    while any(n["state"] == "queued" for n in nodes.values()):
        ready = ready_nodes(graph)
        assert ready, "real scheduler stalled on an acyclic plan"
        stages.append(tuple(sorted(ready)))
        for key in ready:
            nodes[key]["state"] = "succeeded"
    return tuple(stages)


@pytest.mark.parametrize(
    "plan",
    [
        {f"n{i}": node("writer") for i in range(6)},
        {f"n{i}": node(f"w{i}") for i in range(6)},
        {
            "a": node("w1", priority=5),
            "b": node("w2", "a"),
            "c": node("w3", "a"),
            "d": node("w1", "b", "c"),
        },
        {
            "a": node("w1"),
            "b": node("w1"),
            "c": node("w2", "a"),
            "d": node("w2"),
            "e": node("w3", "b", "d"),
        },
        {
            "plan": node("lead", priority=9),
            "impl1": node("w1", "plan"),
            "impl2": node("w2", "plan"),
            "impl3": node("w3", "plan"),
            "review": node("lead", "impl1", "impl2", "impl3"),
        },
    ],
)
def test_simulation_matches_the_real_ready_nodes(plan):
    from omnigent.orchestration.plan_parallelism import _normalise, _simulate_stages

    _count, simulated = _simulate_stages(_normalise(plan))
    assert tuple(tuple(sorted(stage)) for stage in simulated) == _replay_with_ready_nodes(plan)
