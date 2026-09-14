import json
from dataclasses import replace

import pytest

from omnigent.knowledge.catalog import load_catalog
from omnigent.orchestration.specializations import resolve_profile


def worker(kind="design.ui", identity="designer"):
    return {
        "id": identity,
        "role": "worker",
        "session_id": "session-" + identity,
        "scope": "src",
        "charter": "Work within assigned domain",
        "memory": [],
        "specialization": resolve_profile(kind).snapshot(),
    }


def test_domain_filter_precedes_query_ranking():
    from omnigent.knowledge.worker_harness import build_worker_harness

    design = build_worker_harness("root", worker(), "database API storage")
    backend = build_worker_harness("root", worker("backend"), "design UI typography")
    assert design["status"] == backend["status"] == "ready"
    assert {c["group"] for c in design["cards"]} == {"ui-design"}
    assert {c["group"] for c in backend["cards"]} == {"backend"}
    assert all(c["summary"] and c["digest"] for c in design["cards"])


@pytest.mark.parametrize("role", ["jarvis", "product", "technical", "delivery", "manager"])
def test_leadership_gets_no_personal_harness(role):
    from omnigent.knowledge.worker_harness import build_worker_harness

    member = worker()
    member["role"] = role
    assert build_worker_harness("root", member, "design") is None


def test_identity_and_content_are_separate_and_deterministic():
    from omnigent.knowledge.worker_harness import build_worker_harness

    a = build_worker_harness("root", worker(), "layout")
    assert a == build_worker_harness("root", worker(), "layout")
    assert a["id"] != build_worker_harness("root", worker(identity="other"), "layout")["id"]
    assert a["id"] != build_worker_harness("other-project", worker(), "layout")["id"]
    rebound = worker()
    rebound["session_id"] = "replacement-session"
    assert a["id"] == build_worker_harness("root", rebound, "layout")["id"]
    cat = load_catalog()
    updated = replace(
        cat, cards=tuple(replace(c, summary=c.summary + " Updated.") for c in cat.cards)
    )
    b = build_worker_harness("root", worker(), "layout", catalog=updated)
    assert a["id"] == b["id"]
    assert a["digest"] != b["digest"]


def test_generic_worker_does_not_get_design_from_assignment():
    from omnigent.knowledge.worker_harness import build_worker_harness

    member = worker()
    del member["specialization"]
    result = build_worker_harness("root", member, "design UI typography")
    assert result["domain"] == "general"
    assert {c["group"] for c in result["cards"]} == {"engineering-practice"}


def test_missing_domain_is_explicit_and_never_borrows_other_cards():
    from omnigent.knowledge.worker_harness import build_worker_harness

    result = build_worker_harness(
        "root", worker(), "API", catalog=replace(load_catalog(), cards=())
    )
    assert result["status"] == "knowledge_unavailable"
    assert result["cards"] == []


def test_real_prompt_attaches_worker_harness_only():
    from omnigent.runner.project_member_context import member_prompt

    member = worker()
    state = {"root_session_id": "root", "revision": 1, "phase": "ready", "passport": {}}
    prompt = member_prompt(state, member, "design")
    context = json.loads(prompt.split("\nProject context:\n")[1].split("\nAssignment:\n")[0])
    assert context["worker_harness"]["domain"] == "design.ui"
    assert context["worker_harness"]["cards"]
    del member["specialization"]
    member["role"] = "manager"
    prompt = member_prompt(state, member, "coordinate")
    context = json.loads(prompt.split("\nProject context:\n")[1].split("\nAssignment:\n")[0])
    assert "worker_harness" not in context


def test_loader_failure_does_not_leak_paths_or_fabricate_cards(monkeypatch):
    from omnigent.knowledge import worker_harness

    def fail():
        raise OSError("private-host-path")

    monkeypatch.setattr(worker_harness, "load_catalog", fail)
    result = worker_harness.build_worker_harness("root", worker(), "design")
    assert result["status"] == "knowledge_unavailable"
    assert result["cards"] == []
    assert "private-host-path" not in json.dumps(result)


def test_packet_budget_preserves_whole_cards():
    from omnigent.knowledge.worker_harness import MAX_CARD_CHARS, MAX_CARDS, build_worker_harness

    result = build_worker_harness("root", worker("architecture"), "distributed database")
    assert 0 < len(result["cards"]) <= MAX_CARDS
    assert sum(len(json.dumps(c, ensure_ascii=False)) for c in result["cards"]) <= MAX_CARD_CHARS
    catalog = {card.id: card for card in load_catalog().cards}
    assert all(c["summary"] == catalog[c["id"]].summary for c in result["cards"])


def test_worker_cannot_override_domain_with_forged_snapshot():
    from omnigent.knowledge.worker_harness import build_worker_harness

    member = worker("backend")
    member["specialization"]["id"] = "design.ui"
    with pytest.raises(ValueError, match="invalid_specialization_snapshot"):
        build_worker_harness("root", member, "design")
