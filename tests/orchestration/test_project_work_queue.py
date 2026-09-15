"""A ready wave follows dependencies, not the duration of unrelated tasks."""

import pytest

from omnigent.orchestration.project_work_queue import QueueError, compile_graph, ready_nodes


def node(key, member, dependencies=()):
    return {
        "id": key,
        "member_id": member,
        "input": "Implement " + key,
        "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
        "depends_on": list(dependencies),
    }


def test_ready_branch_refills_while_unrelated_branch_is_running():
    graph = compile_graph(
        [
            node("api", "backend"),
            node("ui", "frontend"),
            node("api-review", "reviewer", ["api"]),
            node("integration", "integrator", ["api-review", "ui"]),
        ],
        {"backend", "frontend", "reviewer", "integrator"},
    )
    assert ready_nodes(graph) == ["api", "ui"]
    graph["nodes"]["api"]["state"] = "succeeded"
    graph["nodes"]["ui"]["state"] = "running"
    assert ready_nodes(graph) == ["api-review"]


def test_failure_blocks_only_descendants_and_never_replays_failed_task():
    graph = compile_graph(
        [
            node("api", "backend"),
            node("ui", "frontend"),
            node("review", "reviewer", ["api"]),
        ],
        {"backend", "frontend", "reviewer"},
    )
    graph["nodes"]["api"]["state"] = "failed"
    assert ready_nodes(graph) == ["ui"]


@pytest.mark.parametrize(
    "nodes",
    [
        [node("a", "worker", ["missing"])],
        [node("a", "worker", ["a"])],
        [node("a", "worker", ["b"]), node("b", "worker", ["a"])],
        [node("a", "worker"), node("a", "worker")],
        [node("a", "unknown")],
        [{**node("a", "worker"), "acceptance": {}}],
        [{**node("a", "worker"), "state": "succeeded"}],
    ],
)
def test_invalid_graph_is_refused(nodes):
    with pytest.raises(QueueError):
        compile_graph(nodes, {"worker"})


def test_busy_member_is_not_assigned_two_nodes():
    graph = compile_graph([node("a", "worker"), node("b", "worker")], {"worker"})
    assert ready_nodes(graph) == ["a"]
    graph["nodes"]["a"]["state"] = "claimed"
    assert ready_nodes(graph) == []


def test_paused_graph_never_returns_runnable_work():
    graph = compile_graph([node("a", "worker")], {"worker"})
    graph["paused"] = True
    assert ready_nodes(graph) == []


def test_compile_graph_records_the_plan_shape():
    """Every compiled plan carries its width, including queue v1."""
    from omnigent.orchestration.project_work_queue import compile_graph

    nodes = [
        {
            "id": name,
            "member_id": member,
            "input": "work",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            "depends_on": deps,
        }
        for name, member, deps in (
            ("plan", "lead", []),
            ("a", "w1", ["plan"]),
            ("b", "w2", ["plan"]),
            ("review", "lead", ["a", "b"]),
        )
    ]
    graph = compile_graph(nodes, {"lead", "w1", "w2"})
    assert graph["plan_shape"]["node_count"] == 4
    assert graph["plan_shape"]["scheduled_stages"] == 3
    assert graph["plan_shape"]["collapsed_stages"] == 0
    assert graph["plan_shape"]["effective_width"] == pytest.approx(4 / 3)


def test_plan_shape_is_recorded_even_for_a_serial_plan():
    """Publishing keeps its old rules; the refusal lives at dispatch."""
    from omnigent.orchestration.project_work_queue import compile_graph

    nodes = [
        {
            "id": f"n{index}",
            "member_id": "solo",
            "input": "work",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
        }
        for index in range(5)
    ]
    graph = compile_graph(nodes, {"solo"})
    assert graph["plan_shape"]["scheduled_stages"] == 5
    assert graph["plan_shape"]["collapsed_stages"] == 4
