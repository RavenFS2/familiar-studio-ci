"""Untrusted delivery proposals must not grant authority or invent observed progress."""

from copy import deepcopy

import pytest

from omnigent.orchestration.adaptive_delivery import compile_delivery, content_digest, make_packet
from omnigent.orchestration.project_work_queue import QueueError


def roster():
    return [
        {"id": "writer", "role": "worker", "scope": "src", "provider_family": "openai"},
        {"id": "reviewer", "role": "worker", "scope": "", "provider_family": "anthropic"},
    ]


def proposal() -> dict:
    check = {"kind": "command", "spec": {"command": "python -m pytest tests/test_product.py"}}
    return {
        "contract": {
            "version": 1,
            "outcome": "User can run the calculator",
            "scope_in": ["src"],
            "scope_out": ["deployment"],
            "artifacts": ["src/calculator.py"],
            "risk": "low",
            "authority_profile": "source_writer",
            "quality_floor": [
                {"id": "product", "criterion": "Calculator works", "minimum": 1, "check": check}
            ],
            "environment": "python312-windows",
            "canonical_workspace": "C:/project",
            "canonical_base": "a" * 40,
            "budget": {"max_writers": 2, "max_turns": 10, "deadline_seconds": 600},
            "provider_constraints": [],
            "priorities": ["quality", "time"],
            "stop_conditions": ["ambiguous mutation", "quality failure"],
            "integration_owner": "writer",
            "first_milestone": "runnable",
            "milestones": [
                {
                    "id": "runnable",
                    "outcome": "Run calculator",
                    "nodes": ["calc"],
                    "checks": ["product"],
                }
            ],
        },
        "nodes": [
            {
                "id": "calc",
                "member_id": "writer",
                "input": "Implement calculator",
                "acceptance": check,
                "depends_on": [],
                "delivery": {
                    "capability": "python",
                    "risk": "low",
                    "milestone": "runnable",
                    "read_scope": ["src"],
                    "write_scope": ["src"],
                    "artifact_scope": ["src/calculator.py"],
                    "reviewers": ["reviewer"],
                    "qa_member": "reviewer",
                    "estimate": {
                        "execution_s": [10, 30],
                        "review_s": [2, 5],
                        "integration_s": [2, 5],
                        "rework_s": [0, 10],
                        "confidence": 0.5,
                    },
                },
            }
        ],
    }


def compile_proposal(p=None, members=None):
    p = p or proposal()
    return compile_delivery(p["contract"], p["nodes"], members or roster())


def test_compile_is_bounded_immutable_and_has_no_fabricated_task_or_evidence():
    p = proposal()
    original = deepcopy(p)
    graph = compile_proposal(p)
    assert p == original
    assert graph["version"] == 2
    assert graph["contract"]["digest"] == content_digest(p["contract"])
    assert graph["nodes"]["calc"]["state"] == "queued"
    assert "task_id" not in graph["nodes"]["calc"]
    assert graph["integration_queue"] == []
    assert graph["accepted_milestones"] == []


def test_integration_owner_does_not_require_overlapping_normal_writer_scopes():
    p = proposal()
    p["contract"]["scope_in"].append("other")
    p["contract"]["artifacts"].append("other/result.py")
    p["contract"]["milestones"][0]["nodes"].append("other")
    second = deepcopy(p["nodes"][0])
    second.update(id="other", member_id="writer2")
    second["delivery"].update(
        read_scope=["other"], write_scope=["other"], artifact_scope=["other/result.py"]
    )
    p["nodes"].append(second)
    members = [
        *roster(),
        {"id": "writer2", "role": "worker", "scope": "other", "provider_family": "google"},
    ]
    graph = compile_proposal(p, members)
    assert len(graph["nodes"]) == 2
    assert graph["contract"]["integration_owner"] == "writer"


@pytest.mark.parametrize(
    "field", ["quality_floor", "milestones", "outcome", "canonical_workspace", "stop_conditions"]
)
def test_missing_contract_requirements_fail_closed(field):
    p = proposal()
    del p["contract"][field]
    with pytest.raises(QueueError):
        compile_proposal(p)


@pytest.mark.parametrize(
    "change",
    [
        {"reviewers": ["writer"]},
        {"qa_member": "writer"},
        {"reviewers": []},
        {"write_scope": ["../secrets"]},
        {"write_scope": ["other"]},
        {"milestone": "absent"},
        {"state": "accepted"},
        {"estimate": {"execution_s": [30, 10]}},
    ],
)
def test_invalid_or_self_verifying_assignments_are_rejected(change):
    p = proposal()
    p["nodes"][0]["delivery"].update(change)
    with pytest.raises(QueueError):
        compile_proposal(p)


def test_review_identity_must_have_read_only_authority():
    members = roster()
    members[1]["scope"] = "tests"
    with pytest.raises(QueueError, match=r"read.only"):
        compile_proposal(members=members)


def test_medium_risk_requires_independent_families_and_synthesis():
    p = proposal()
    p["contract"]["risk"] = "medium"
    p["nodes"][0]["delivery"]["risk"] = "medium"
    with pytest.raises(QueueError, match="quorum"):
        compile_proposal(p)


def test_packet_requires_transactionally_bound_task_ids_and_is_digest_bound():
    graph = compile_proposal()
    with pytest.raises(QueueError, match="Task"):
        make_packet(graph, graph["nodes"]["calc"])
    graph.update(parent_task_id="parent", id="graph", graph_version=1)
    graph["nodes"]["calc"]["task_id"] = "child"
    packet = make_packet(graph, graph["nodes"]["calc"])
    assert packet["task_id"] == "child"
    assert packet["canonical_base"] == "a" * 40
    assert packet["integration_owner"] == "writer"
    digest = packet.pop("digest")
    assert digest == content_digest(packet)
    packet["write_scope"].append("escape")
    assert graph["nodes"]["calc"]["delivery"]["write_scope"] == ["src"]


def test_milestone_cut_and_quality_predicates_must_exist():
    p = proposal()
    p["contract"]["milestones"][0]["checks"] = ["made-up"]
    with pytest.raises(QueueError):
        compile_proposal(p)


def test_user_cannot_supply_platform_observations_or_duplicate_predicates():
    p = proposal()
    p["contract"]["observations"] = [{"passed": True}]
    with pytest.raises(QueueError):
        compile_proposal(p)


@pytest.mark.parametrize(
    "change",
    [
        {"risk": {}},
        {"canonical_base": "a" * 41},
        {"scope_out": ["src/calculator.py"]},
    ],
)
def test_contract_cannot_weaken_authority_or_use_ambiguous_identity(change):
    p = proposal()
    p["contract"].update(change)
    with pytest.raises(QueueError):
        compile_proposal(p)


def test_every_milestone_keeps_the_full_quality_floor():
    p = proposal()
    extra = deepcopy(p["contract"]["quality_floor"][0])
    extra["id"] = "security"
    p["contract"]["quality_floor"].append(extra)
    with pytest.raises(QueueError, match="quality floor"):
        compile_proposal(p)


def test_boolean_check_cannot_claim_a_numeric_threshold_it_does_not_measure():
    p = proposal()
    p["contract"]["quality_floor"][0]["minimum"] = 0.9
    with pytest.raises(QueueError, match="minimum"):
        compile_proposal(p)
    p = proposal()
    p["contract"]["quality_floor"] *= 2
    with pytest.raises(QueueError):
        compile_proposal(p)
