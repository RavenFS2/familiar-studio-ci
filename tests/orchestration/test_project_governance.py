import pytest

from omnigent.orchestration.project_governance import (
    GovernanceError,
    initial_state,
    transition,
    view,
)


def state():
    members = [
        {
            "id": role,
            "role": role,
            "provider_family": family,
            "route": family,
            "account_key": family,
            "supervisor_id": None,
            "charter": role,
            "scope": "",
            "session_id": None,
        }
        for role, family in zip(
            ("product", "technical", "delivery"), ("openai", "anthropic", "google"), strict=True
        )
    ]
    members.append(
        {
            "id": "dev",
            "role": "worker",
            "provider_family": "openai",
            "route": "openai",
            "account_key": "openai",
            "supervisor_id": "technical",
            "charter": "Implement backend",
            "scope": "src/backend",
            "session_id": None,
        }
    )
    return initial_state(
        "root",
        dict.fromkeys(
            (
                "goal",
                "outcome",
                "scope_in",
                "scope_out",
                "acceptance",
                "tools",
                "environment",
                "first_milestone",
            ),
            "specified",
        ),
        members,
        {"max_active": 3, "max_dispatches": 10, "max_per_account": 2},
    )


def council_bound():
    result = state()
    for role in ("product", "technical", "delivery"):
        result = transition(result, "root", "reserve", {"member_id": role, "reservation_id": role})
        result = transition(
            result, "root", "bind", {"reservation_id": role, "session_id": "s-" + role}
        )
        result = transition(result, "root", "release", {"reservation_id": role})
    return result


def test_abandon_releases_a_terminal_dispatch_with_an_audit_reason():
    result = state()
    result = transition(
        result, "root", "reserve", {"member_id": "product", "reservation_id": "work"}
    )
    result = transition(result, "root", "bind", {"reservation_id": "work", "session_id": "worker"})

    result = transition(
        result,
        "root",
        "abandon",
        {"reservation_id": "work", "reason": "cancelled after verified artifacts"},
    )

    assert result["reservations"]["work"] == {
        "member_id": "product",
        "actor_session_id": "root",
        "status": "released",
        "session_id": "worker",
        "release_outcome": "abandoned",
        "release_reason": "cancelled after verified artifacts",
    }
    invalid = transition(
        state(),
        "root",
        "reserve",
        {"member_id": "product", "reservation_id": "missing-reason"},
    )
    invalid = transition(
        invalid,
        "root",
        "bind",
        {"reservation_id": "missing-reason", "session_id": "worker"},
    )
    with pytest.raises(GovernanceError, match="invalid release reason"):
        transition(
            invalid,
            "root",
            "abandon",
            {"reservation_id": "missing-reason", "reason": ""},
        )


def test_blind_proposals_and_real_session_attribution():
    result = council_bound()
    before = result.copy()
    result = transition(result, "s-product", "propose", {"text": "private proposal"})
    assert result["proposals"] == {"product": "private proposal"}
    assert view(result, "s-technical")["proposals"] == {}
    assert before["proposals"] == {}
    with pytest.raises(GovernanceError):
        transition(result, "outsider", "propose", {"text": "forged"})
    with pytest.raises(GovernanceError):
        transition(result, "s-technical", "discuss", {"text": "too early"})
    for role in ("technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role})
    assert result["phase"] == "debate"
    assert len(view(result, "s-technical")["proposals"]) == 3


def test_council_submissions_have_a_bounded_readable_size():
    result = council_bound()
    result = transition(result, "s-product", "propose", {"text": "x" * 6000})
    with pytest.raises(GovernanceError, match="invalid proposal"):
        transition(result, "s-technical", "propose", {"text": "x" * 6001})

    for role in ("technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role})
    result = transition(result, "s-product", "discuss", {"text": "x" * 6000})
    with pytest.raises(GovernanceError, match="invalid discussion"):
        transition(result, "s-technical", "discuss", {"text": "x" * 6001})


def test_decision_extra_resolutions_identify_unknown_keys():
    result = council_bound()
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role})
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "discuss", {"text": role})
    with pytest.raises(GovernanceError, match="unknown resolution keys: extra"):
        transition(
            result, "root", "decide", {"summary": "ship", "resolutions": {"extra": "agree"}}
        )


def test_decision_requires_objection_disposition_and_hierarchy():
    result = council_bound()
    with pytest.raises(GovernanceError):
        transition(result, "s-technical", "reserve", {"member_id": "dev", "reservation_id": "w"})
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role})
    result = transition(result, "s-product", "discuss", {"text": "overscoped", "objection": True})
    for role in ("technical", "delivery"):
        result = transition(result, "s-" + role, "discuss", {"text": "agree"})
    with pytest.raises(GovernanceError):
        transition(result, "root", "decide", {"summary": "go", "resolutions": {}})
    objection_id = result["discussion"][0]["id"]
    result = transition(
        result,
        "root",
        "decide",
        {"summary": "reduce scope", "resolutions": {objection_id: "removed feature"}},
    )
    with pytest.raises(GovernanceError):
        transition(result, "s-product", "reserve", {"member_id": "dev", "reservation_id": "w"})
    result = transition(
        result, "s-technical", "reserve", {"member_id": "dev", "reservation_id": "w"}
    )
    result = transition(
        result, "s-technical", "bind", {"reservation_id": "w", "session_id": "worker"}
    )
    result = transition(result, "worker", "remember", {"text": "Persistent lesson"})
    assert view(result, "worker")["members"][-1]["memory"] == ["Persistent lesson"]
    assert view(result, "s-product")["members"][-1]["memory"] == []
    with pytest.raises(GovernanceError):
        transition(
            result, "s-technical", "reserve", {"member_id": "dev", "reservation_id": "another"}
        )


def test_roster_validation_and_limits():
    result = state()
    result["members"][1]["provider_family"] = "openai"
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])
    result = state()
    result["members"][-1]["supervisor_id"] = "dev"
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])
    result = state()
    result["limits"]["max_active"] = 1
    result = transition(result, "root", "reserve", {"member_id": "product", "reservation_id": "p"})
    with pytest.raises(GovernanceError):
        transition(result, "root", "reserve", {"member_id": "technical", "reservation_id": "t"})
    with pytest.raises(GovernanceError):
        transition(result, "root", "reserve", {"member_id": "product", "reservation_id": "p"})


@pytest.mark.parametrize("family", ["unknown", " UNKNOWN ", "unspecified", "auto"])
def test_unknown_council_family_is_not_independence(family):
    result = state()
    result["members"][0]["provider_family"] = family
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])


@pytest.mark.parametrize(
    "scope", ["../outside", "/absolute", "C:/outside", "src/../other", "src//x"]
)
def test_invalid_scope_cannot_be_delegated(scope):
    result = state()
    result["members"][-1]["scope"] = scope
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])


def test_rebinding_preserves_memory_and_revokes_previous_session():
    result = council_bound()
    result = transition(result, "s-product", "remember", {"text": "Keep the goal small"})
    result = transition(
        result, "root", "reserve", {"member_id": "product", "reservation_id": "p2"}
    )
    result = transition(
        result, "root", "bind", {"reservation_id": "p2", "session_id": "new-product"}
    )
    with pytest.raises(GovernanceError):
        view(result, "s-product")
    assert view(result, "new-product")["members"][0]["memory"] == ["Keep the goal small"]
    with pytest.raises(GovernanceError):
        transition(result, "root", "revise", {})
    result = transition(result, "root", "release", {"reservation_id": "p2"})
    revision = result["revision"]
    result = transition(result, "root", "revise", {})
    assert result["revision"] == revision + 1
    assert result["members"][0]["memory"] == ["Keep the goal small"]
    assert result["phase"] == "blind"
    assert len(result["reservations"]) == 4


def test_account_total_budget_and_memory_bounds():
    result = state()
    result["members"][1]["account_key"] = result["members"][0]["account_key"]
    result["limits"]["max_per_account"] = 1
    result["limits"]["max_dispatches"] = 1
    result = transition(result, "root", "reserve", {"member_id": "product", "reservation_id": "p"})
    with pytest.raises(GovernanceError):
        transition(result, "root", "reserve", {"member_id": "technical", "reservation_id": "t"})
    result = transition(result, "root", "bind", {"reservation_id": "p", "session_id": "p-session"})
    result = transition(result, "root", "release", {"reservation_id": "p"})
    with pytest.raises(GovernanceError):
        transition(result, "root", "reserve", {"member_id": "technical", "reservation_id": "t"})
    for _ in range(8):
        result = transition(result, "p-session", "remember", {"text": "x" * 2000})
    with pytest.raises(GovernanceError):
        transition(result, "p-session", "remember", {"text": "exhausted"})


def test_chair_cannot_forge_proposals_and_all_discussions_required():
    result = council_bound()
    with pytest.raises(GovernanceError):
        transition(result, "root", "propose", {"text": "on behalf of everyone"})
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role})
    with pytest.raises(GovernanceError):
        transition(result, "root", "decide", {"summary": "go"})
    result = transition(result, "s-product", "discuss", {"text": "agree"})
    with pytest.raises(GovernanceError):
        transition(result, "s-product", "discuss", {"text": "again"})


@pytest.mark.parametrize("role", [[], {}, 42, None])
def test_malformed_role_is_a_domain_error(role):
    result = state()
    result["members"][0]["role"] = role
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])


@pytest.mark.parametrize("action", ["bind", "release"])
@pytest.mark.parametrize("reservation_id", [{}, [], None, 42])
def test_malformed_reservation_is_a_domain_error(action, reservation_id):
    with pytest.raises(GovernanceError):
        transition(state(), "root", action, {"reservation_id": reservation_id})


def test_windows_case_aliases_cannot_double_assign_scope():
    result = state()
    extra = {**result["members"][-1], "id": "other", "scope": "SRC/Backend"}
    result["members"].append(extra)
    with pytest.raises(GovernanceError):
        initial_state("root", result["passport"], result["members"], result["limits"])


def test_integration_worker_waits_for_scoped_writers_and_excludes_them():
    result = state()
    result["members"].append({**result["members"][-1], "id": "integrator", "scope": "."})
    result = initial_state("root", result["passport"], result["members"], result["limits"])
    # Exercise reservation admission independent of the covered council protocol.
    result["phase"] = "ready"
    result = transition(result, "root", "reserve", {"member_id": "dev", "reservation_id": "dev1"})
    with pytest.raises(GovernanceError, match="active worker scope"):
        transition(
            result, "root", "reserve", {"member_id": "integrator", "reservation_id": "int1"}
        )
    result = transition(result, "root", "release", {"reservation_id": "dev1"})
    result = transition(
        result, "root", "reserve", {"member_id": "integrator", "reservation_id": "int1"}
    )
    with pytest.raises(GovernanceError, match="active worker scope"):
        transition(result, "root", "reserve", {"member_id": "dev", "reservation_id": "dev2"})
    result = transition(result, "root", "release", {"reservation_id": "int1"})
    result = transition(result, "root", "reserve", {"member_id": "dev", "reservation_id": "dev2"})
    assert result["reservations"]["dev2"]["status"] == "reserved"
