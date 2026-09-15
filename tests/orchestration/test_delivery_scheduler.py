"""Accepted critical-path benefit never buys permission or compensates for quality."""

from copy import deepcopy

from omnigent.orchestration.delivery_scheduler import forecast, propose_routes, schedule
from tests.orchestration.test_adaptive_delivery import compile_proposal, roster


def graph_with_two_writers():
    graph = compile_proposal()
    graph["nodes"]["calc"]["delivery"]["estimate"]["execution_s"] = [30, 60]
    graph["nodes"]["other"] = deepcopy(graph["nodes"]["calc"])
    graph["nodes"]["other"].update(id="other", member_id="writer2")
    graph["nodes"]["other"]["delivery"]["write_scope"] = ["other"]
    graph["nodes"]["other"]["delivery"]["artifact_scope"] = ["other/file.py"]
    graph["nodes"]["other"]["delivery"].update(reviewers=["reviewer2"], qa_member="reviewer2")
    members = [
        *roster(),
        {"id": "writer2", "role": "worker", "scope": "other", "provider_family": "google"},
        {"id": "reviewer2", "role": "worker", "scope": "", "provider_family": "anthropic"},
    ]
    return graph, members


def observations(graph):
    return [
        {
            "member_id": node["member_id"],
            "capability": "python",
            "risk": "low",
            "environment": "python312-windows",
            "quality_pass": True,
            "accepted": True,
            "duration_s": 30,
            "source": "platform_observed",
            "task_id": f"t{i}",
            "attempt": 1,
            "artifact_digest": "b" * 64,
            "stratum": "current",
        }
        for node in graph["nodes"].values()
        for i in range(12)
    ]


def test_forecast_contains_review_integration_rework_and_confidence():
    graph = compile_proposal()
    result = forecast(graph)
    assert result["range_s"] == [14, 50]
    assert result["confidence"] == 0.5
    assert result["critical_path"] == ["calc"]
    assert result["basis"] == "predicted"


def test_dependencies_unlock_only_after_accepted_integrated_evidence():
    graph, members = graph_with_two_writers()
    graph["nodes"]["other"]["depends_on"] = ["calc"]
    graph["nodes"]["calc"]["state"] = "review_passed"
    assert schedule(graph, observations(graph), members)["ready"] == []
    graph["nodes"]["calc"].update(
        state="accepted", accepted_digest="c" * 64, accepted_attempt=1, attempt=1
    )
    assert schedule(graph, observations(graph), members)["ready"] == ["other"]
    graph["nodes"]["calc"]["attempt"] = 2
    assert schedule(graph, observations(graph), members)["ready"] == []


def test_unknown_route_gets_one_low_risk_canary_and_no_parallel_claim():
    graph, members = graph_with_two_writers()
    result = schedule(graph, [], members)
    assert len(result["ready"]) == 1
    assert result["canary"] == result["ready"]
    assert result["comparison"] == "insufficient evidence"


def test_unreviewed_canary_does_not_authorize_another_canary_on_that_member():
    graph, members = graph_with_two_writers()
    graph["nodes"]["calc"].update(state="self_checked", canary=True)
    graph["nodes"]["other"]["member_id"] = "writer"
    assert schedule(graph, [], members)["ready"] == []


def test_independent_work_can_admit_another_writer_when_gain_is_positive():
    graph, members = graph_with_two_writers()
    result = schedule(graph, observations(graph), members)
    assert len(result["ready"]) == 2
    assert result["marginal_gain_s"]["other"] > 0


def test_integration_overhead_or_scope_overlap_refuses_extra_writer():
    graph, members = graph_with_two_writers()
    graph["nodes"]["other"]["delivery"]["estimate"]["integration_s"] = [100, 200]
    result = schedule(graph, observations(graph), members)
    assert len(result["ready"]) == 1
    graph, members = graph_with_two_writers()
    graph["nodes"]["other"]["delivery"]["write_scope"] = ["SRC/subfolder"]
    assert len(schedule(graph, observations(graph), members)["ready"]) == 1


def test_uncertain_work_holds_scope_and_never_replays():
    graph, members = graph_with_two_writers()
    graph["nodes"]["calc"]["state"] = "uncertain"
    graph["nodes"]["other"]["delivery"]["write_scope"] = ["src"]
    result = schedule(graph, observations(graph), members)
    assert result["ready"] == []
    assert "calc" not in result["canary"]


def test_agent_reported_samples_have_zero_selection_weight():
    graph, members = graph_with_two_writers()
    claimed = observations(graph)
    for entry in claimed:
        entry["source"] = "agent_reported"
    assert len(schedule(graph, claimed, members)["ready"]) == 1


def test_quality_is_lexicographically_before_time():
    graph, members = graph_with_two_writers()
    graph["contract"]["budget"]["max_writers"] = 1
    evidence = observations(graph)
    for entry in evidence:
        if entry["member_id"] == "writer":
            entry.update(quality_pass=False, accepted=False, duration_s=1)
    assert schedule(graph, evidence, members)["ready"] == ["other"]


def test_route_reproposal_requires_observed_generation_and_preserves_active_assignments():
    from omnigent.orchestration.capability_ledger import route_stratum

    graph, members = graph_with_two_writers()
    alternate = members[-2]
    alternate.update(scope="src", model="observed-fixture", harness="fixture", route="google")
    evidence = observations(graph)
    for event in evidence:
        event.update(
            execution_recorded=True,
            observed_model="observed-fixture",
            stratum=route_stratum("observed-fixture", "fixture", graph["contract"]["environment"]),
        )
    assert propose_routes(graph, evidence, members) == {"calc": "writer2"}
    graph["nodes"]["calc"]["state"] = "running"
    assert propose_routes(graph, evidence, members) == {}
    graph["nodes"]["calc"]["state"] = "queued"
    alternate["model"] = "new-unobserved-model"
    assert propose_routes(graph, evidence, members) == {}
