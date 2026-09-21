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


def test_a_node_without_a_scope_inherits_its_member_scope():
    graph = compile_graph(
        [node("api", "backend"), {**node("ui", "frontend"), "scope": "ui/widgets"}],
        {"backend", "frontend"},
        member_scopes={"backend": "src", "frontend": "ui"},
    )
    assert graph["nodes"]["api"]["scope"] == "src"
    assert graph["nodes"]["ui"]["scope"] == "ui/widgets"


def test_a_plan_without_member_scopes_keeps_its_nodes_unscoped():
    """Queue v1 callers that never declared scopes are not retroactively broken."""
    graph = compile_graph([node("api", "backend")], {"backend"})
    assert graph["nodes"]["api"]["scope"] == ""


def test_two_parallel_nodes_in_one_directory_are_refused_with_the_pair():
    with pytest.raises(QueueError, match="api, ui"):
        compile_graph(
            [node("api", "backend"), node("ui", "frontend")],
            {"backend", "frontend"},
            member_scopes={"backend": "src", "frontend": "src/api"},
        )


def test_the_same_directory_is_accepted_once_a_dependency_orders_it():
    graph = compile_graph(
        [node("api", "backend"), node("ui", "frontend", ["api"])],
        {"backend", "frontend"},
        member_scopes={"backend": "src", "frontend": "src"},
    )
    assert graph["nodes"]["ui"]["scope"] == "src"


@pytest.mark.parametrize("scope", ["../outside", "/absolute", "C:/outside", "src/../other", 4])
def test_an_invalid_node_scope_is_refused(scope):
    with pytest.raises(QueueError):
        compile_graph([{**node("a", "worker"), "scope": scope}], {"worker"})


def test_ready_nodes_never_runs_two_overlapping_scopes_at_once():
    graph = compile_graph(
        [node("api", "backend"), node("ui", "frontend", ["api"]), node("docs", "writer")],
        {"backend", "frontend", "writer"},
        member_scopes={"backend": "src/api", "frontend": "src", "writer": "docs"},
    )
    # The compiler accepted the overlap because ui depends on api. Selection
    # settles the same question again for whatever is actually running.
    graph["nodes"]["ui"]["depends_on"] = []
    assert ready_nodes(graph) == ["api", "docs"]
    graph["nodes"]["api"]["state"] = "running"
    assert ready_nodes(graph) == ["docs"]
    graph["nodes"]["api"]["state"] = "succeeded"
    assert ready_nodes(graph) == ["ui", "docs"]


def test_a_legacy_graph_without_scopes_still_schedules():
    graph = compile_graph([node("a", "w1"), node("b", "w2")], {"w1", "w2"})
    for item in graph["nodes"].values():
        item.pop("scope")
    assert ready_nodes(graph) == ["a", "b"]


def test_an_open_decision_blocks_only_the_nodes_it_names():
    graph = compile_graph(
        [node("api", "backend"), node("ui", "frontend"), node("review", "reviewer", ["api"])],
        {"backend", "frontend", "reviewer"},
    )
    assert ready_nodes(graph, blocked_nodes={"api": "decision-1"}) == ["ui"]
    assert ready_nodes(graph, blocked_nodes={}) == ["api", "ui"]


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
