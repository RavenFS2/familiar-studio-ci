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


def publish_graph(result, nodes=None):
    """Give the project a runnable work graph.

    Worker dispatch requires one: the platform refuses to seat a writer
    outside a graph that can run wide. Tests that only care about
    reservation mechanics still need a real graph, so this builds the
    smallest one that passes — two independent nodes on two members.
    """
    from omnigent.orchestration.project_work_queue import compile_graph

    if nodes is None:
        nodes = [
            {
                "id": "n1",
                "member_id": "dev",
                "input": "implement",
                "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            },
            {
                "id": "n2",
                "member_id": "integrator",
                "input": "integrate",
                "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            },
        ]
    member_ids = {member["id"] for member in result["members"]}
    result["work_queue"] = compile_graph(
        [node for node in nodes if node["member_id"] in member_ids], member_ids
    )
    return result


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
    result = publish_graph(result)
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


# ── A plan is required once two writers run at the same time ──


def ready_project():
    result = state()
    result["members"].append(
        {
            "id": "integrator",
            "role": "worker",
            "provider_family": "anthropic",
            "route": "anthropic",
            "account_key": "anthropic",
            "supervisor_id": "technical",
            "charter": "Integrate",
            "scope": "src/frontend",
            "session_id": None,
        }
    )
    result["phase"] = "ready"
    return result


def seat_first_worker(result):
    """One writer at a time needs no plan; hierarchical delegation ships that way."""
    return transition(result, "root", "reserve", {"member_id": "dev", "reservation_id": "first"})


def test_a_single_worker_runs_without_a_plan():
    result = seat_first_worker(ready_project())
    assert result["reservations"]["first"]["member_id"] == "dev"


def test_the_second_concurrent_worker_requires_a_plan():
    result = seat_first_worker(ready_project())
    with pytest.raises(GovernanceError, match="second concurrent worker"):
        transition(result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"})


def test_releasing_the_first_worker_restores_plan_free_dispatch():
    """Sequential delegation stays available; only overlap needs the statement."""
    result = seat_first_worker(ready_project())
    result = transition(result, "root", "release", {"reservation_id": "first"})
    result = transition(
        result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"}
    )
    assert result["reservations"]["w"]["member_id"] == "integrator"


def test_council_seats_do_not_need_a_plan():
    """Deliberation produces the plan; requiring one to make one deadlocks."""
    result = state()
    result = transition(result, "root", "reserve", {"member_id": "product", "reservation_id": "c"})
    assert result["reservations"]["c"]["member_id"] == "product"


def test_a_collapsed_plan_is_refused_by_name():
    """Independent nodes on one member: the measured shape of 2.72."""
    result = ready_project()
    nodes = [
        {
            "id": f"n{index}",
            "member_id": "dev",
            "input": "work",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
        }
        for index in range(4)
    ]
    result = seat_first_worker(publish_graph(result, nodes))
    with pytest.raises(GovernanceError, match="runs sequentially") as excinfo:
        transition(result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"})
    assert "give distinct members to n0, n1, n2, n3" in str(excinfo.value)


def test_a_wide_plan_admits_the_second_worker():
    result = seat_first_worker(publish_graph(ready_project()))
    result = transition(
        result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"}
    )
    assert result["reservations"]["w"]["member_id"] == "integrator"


def test_an_honest_chain_admits_the_second_worker():
    """Some work is sequential; refusing it would ban such projects outright."""
    nodes = [
        {
            "id": "a",
            "member_id": "dev",
            "input": "first",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
        },
        {
            "id": "b",
            "member_id": "integrator",
            "input": "second",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            "depends_on": ["a"],
        },
    ]
    result = seat_first_worker(publish_graph(ready_project(), nodes))
    result = transition(
        result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"}
    )
    assert result["reservations"]["w"]["member_id"] == "integrator"


def test_an_unmeasurable_plan_does_not_invent_a_refusal():
    """The queue compiler already validated it; an unknown shape is not a defect."""
    result = ready_project()
    result["work_queue"] = {"version": 1, "paused": False, "nodes": {"n1": {"state": "queued"}}}
    result = seat_first_worker(result)
    result = transition(
        result, "root", "reserve", {"member_id": "integrator", "reservation_id": "w"}
    )
    assert result["reservations"]["w"]["member_id"] == "integrator"


# ── The production protocol is agreed before development ──


def delivery_protocol(**overrides):
    base = {
        "repository": "git@github.com:acme/shop.git",
        "branch": "main",
        "domain": "shop.example.com",
        "deploy_command": "make deploy",
        "status_command": "systemctl status shop",
        "logs_command": "journalctl -u shop -n 200",
        "rollback_command": "make rollback",
        "staging": "available",
        "acceptance_scenario": "GET https://shop.example.com/health returns 200.",
        "infrastructure_owner": "ops@acme.example",
    }
    base.update(overrides)
    return base


def test_a_project_without_a_production_target_needs_no_protocol():
    """The eight passport fields are what they always were."""
    result = state()
    assert "production_target" not in result["passport"]
    assert "delivery_protocol" not in result["passport"]


def test_a_production_target_without_a_protocol_is_refused_by_field_name():
    result = state()
    passport = {**result["passport"], "production_target": True}
    with pytest.raises(GovernanceError, match="delivery_protocol") as excinfo:
        initial_state("root", passport, result["members"], result["limits"])
    assert "production_target" in str(excinfo.value)
    incomplete = {**passport, "delivery_protocol": delivery_protocol(deploy_command="TODO")}
    with pytest.raises(GovernanceError, match="deploy_command"):
        initial_state("root", incomplete, result["members"], result["limits"])


def test_a_production_target_with_a_complete_protocol_starts():
    result = state()
    passport = {
        **result["passport"],
        "production_target": True,
        "delivery_protocol": delivery_protocol(),
    }
    accepted = initial_state("root", passport, result["members"], result["limits"])
    assert accepted["passport"]["delivery_protocol"]["rollback_command"] == "make rollback"
    assert accepted["passport"]["production_target"] is True


def test_a_declared_protocol_is_validated_even_without_a_production_target():
    """A protocol nobody checks is the free text this rule replaces."""
    result = state()
    passport = {**result["passport"], "delivery_protocol": delivery_protocol(branch=4)}
    with pytest.raises(GovernanceError, match="branch"):
        initial_state("root", passport, result["members"], result["limits"])


@pytest.mark.parametrize("flag", ["true", 1, None, "yes"])
def test_production_target_must_be_a_boolean(flag):
    result = state()
    passport = {**result["passport"], "production_target": flag}
    with pytest.raises(GovernanceError, match="production_target"):
        initial_state("root", passport, result["members"], result["limits"])


def test_revise_cannot_drop_the_protocol_a_production_target_requires():
    result = state()
    passport = {
        **result["passport"],
        "production_target": True,
        "delivery_protocol": delivery_protocol(),
    }
    accepted = initial_state("root", passport, result["members"], result["limits"])
    with pytest.raises(GovernanceError, match="delivery_protocol"):
        transition(
            accepted,
            "root",
            "revise",
            {"passport": {**result["passport"], "production_target": True}},
        )


# ── External questions as part of the plan ──


def manager_project():
    """A ready project whose technical seat supervises a manager."""
    result = state()
    result["members"].append(
        {
            "id": "lead",
            "role": "manager",
            "provider_family": "openai",
            "route": "openai",
            "account_key": "openai",
            "supervisor_id": "technical",
            "charter": "Organize",
            "scope": "src",
            "session_id": None,
        }
    )
    result = initial_state("root", result["passport"], result["members"], result["limits"])
    result["members"][-1]["session_id"] = "s-lead"
    result["phase"] = "ready"
    return result


def test_a_manager_may_open_a_decision_a_worker_may_not():
    result = manager_project()
    payload = {
        "question": "Which payment provider may we charge?",
        "responsible": "user",
        "blocks": ["checkout"],
        "draft_message": "Checkout needs the provider before it can be built.",
    }
    opened = transition(result, "s-lead", "decision_open", payload, now=1000.0)
    item = opened["decisions"]["decision-1"]
    assert item["status"] == "open"
    assert item["opened_at"] == 1000.0
    assert item["blocks"] == ["checkout"]
    root_opened = transition(result, "root", "decision_open", payload, now=1000.0)
    assert root_opened["decisions"]["decision-1"]["responsible"] == "user"
    result = transition(result, "root", "reserve", {"member_id": "dev", "reservation_id": "d"})
    result = transition(result, "root", "bind", {"reservation_id": "d", "session_id": "s-dev"})
    with pytest.raises(GovernanceError, match="root or a manager"):
        transition(result, "s-dev", "decision_open", payload, now=1000.0)


def test_only_root_answers_or_withdraws_a_decision():
    result = manager_project()
    result = transition(
        result,
        "s-lead",
        "decision_open",
        {"question": "Which provider?", "responsible": "user", "blocks": ["checkout"]},
        now=1000.0,
    )
    with pytest.raises(GovernanceError, match="only root may answer"):
        transition(
            result, "s-lead", "decision_answer", {"decision_id": "decision-1", "answer": "Stripe"}
        )
    answered = transition(
        result,
        "root",
        "decision_answer",
        {"decision_id": "decision-1", "answer": "Stripe only"},
        now=2000.0,
    )
    item = answered["decisions"]["decision-1"]
    assert item["status"] == "answered"
    assert item["answer"] == "Stripe only"
    assert item["resolved_at"] == 2000.0
    with pytest.raises(GovernanceError, match="already resolved"):
        transition(
            answered, "root", "decision_withdraw", {"decision_id": "decision-1"}, now=3000.0
        )
    withdrawn = transition(
        result, "root", "decision_withdraw", {"decision_id": "decision-1"}, now=2500.0
    )
    assert withdrawn["decisions"]["decision-1"]["status"] == "withdrawn"
    with pytest.raises(GovernanceError, match="unknown decision"):
        transition(result, "root", "decision_answer", {"decision_id": "ghost", "answer": "x"})


def test_an_open_decision_does_not_stop_the_project_from_running():
    """The whole point: the branch that needs the answer waits, the rest does not."""
    from omnigent.orchestration.decision_registry import blocking_decisions
    from omnigent.orchestration.project_work_queue import ready_nodes

    nodes = [
        {
            "id": key,
            "member_id": member,
            "input": "work",
            "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
        }
        for key, member in (("n1", "dev"), ("n2", "lead"))
    ]
    result = publish_graph(manager_project(), nodes)
    result = transition(
        result,
        "root",
        "decision_open",
        {"question": "Which provider?", "responsible": "user", "blocks": ["n1"]},
        now=1000.0,
    )
    blocked = blocking_decisions(result["decisions"])
    assert ready_nodes(result["work_queue"], blocked_nodes=blocked) == ["n2"]
    answered = transition(
        result, "root", "decision_answer", {"decision_id": "decision-1", "answer": "Stripe"}
    )
    assert ready_nodes(
        answered["work_queue"], blocked_nodes=blocking_decisions(answered["decisions"])
    ) == ["n1", "n2"]


def test_a_decision_may_only_block_nodes_of_the_published_graph():
    result = publish_graph(manager_project())
    with pytest.raises(GovernanceError, match="unknown queue node"):
        transition(
            result,
            "root",
            "decision_open",
            {"question": "Which provider?", "responsible": "user", "blocks": ["ghost"]},
            now=1000.0,
        )


def test_a_decision_without_a_graph_may_still_name_the_nodes_it_will_block():
    """Questions arrive before the plan does; naming a future node is not an error."""
    result = transition(
        manager_project(),
        "root",
        "decision_open",
        {"question": "Which provider?", "responsible": "user", "blocks": ["not-yet"]},
        now=1000.0,
    )
    assert result["decisions"]["decision-1"]["blocks"] == ["not-yet"]


# ── Council quorum and fault tolerance ──


def opened_council(now=1000.0):
    """A bound council whose blind round the server opened at ``now``."""
    result = council_bound()
    result["timing"] = {"started_at": now, "deadline_at": None, "blind_opened_at": now}
    return result


def test_council_seat_timeout_is_a_validated_limit():
    result = state()
    limits = {**result["limits"], "council_seat_timeout_seconds": 60}
    accepted = initial_state("root", result["passport"], result["members"], limits)
    assert accepted["limits"]["council_seat_timeout_seconds"] == 60
    for bad in (0, -1, True, 86401, 1.5, "60"):
        with pytest.raises(GovernanceError, match="council_seat_timeout_seconds"):
            initial_state(
                "root",
                result["passport"],
                result["members"],
                {**result["limits"], "council_seat_timeout_seconds": bad},
            )


def test_two_proposals_before_the_seat_timeout_keep_the_round_blind():
    result = opened_council()
    result = transition(result, "s-product", "propose", {"text": "p"}, now=1100.0)
    result = transition(result, "s-technical", "propose", {"text": "t"}, now=1200.0)
    assert result["phase"] == "blind"
    assert "absent_seats" not in result
    with pytest.raises(GovernanceError, match="SEAT_TIMEOUT_PENDING"):
        transition(result, "root", "advance", {}, now=1300.0)


def test_quorum_advances_past_an_absent_seat_after_the_timeout():
    result = opened_council()
    result = transition(result, "s-product", "propose", {"text": "p"}, now=1100.0)
    result = transition(result, "s-technical", "propose", {"text": "t"}, now=1901.0)
    assert result["phase"] == "debate"
    assert result["absent_seats"] == ["delivery"]
    assert result["timing"]["debate_opened_at"] == 1901.0
    assert result["dissents"] == [
        {
            "id": "absent-delivery",
            "member_id": "delivery",
            "phase": "blind",
            "kind": "absent",
            "detail": "no submission within 900s",
        }
    ]
    assert len(view(result, "s-technical")["proposals"]) == 2
    with pytest.raises(GovernanceError, match="blind council proposal required"):
        transition(result, "s-delivery", "propose", {"text": "late"}, now=1902.0)


def test_root_advance_resolves_a_stalled_blind_round():
    """The live incident: two seats proposed, the third never did, nothing else fired."""
    result = opened_council()
    for role in ("product", "technical"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1100.0)
    with pytest.raises(GovernanceError, match="SEAT_TIMEOUT_PENDING"):
        transition(result, "root", "advance", {}, now=1500.0)
    with pytest.raises(GovernanceError, match="only root may advance"):
        transition(result, "s-product", "advance", {}, now=2000.0)
    result = transition(result, "root", "advance", {}, now=2000.0)
    assert result["phase"] == "debate"
    assert result["absent_seats"] == ["delivery"]
    with pytest.raises(GovernanceError, match="blind round"):
        transition(result, "root", "advance", {}, now=2001.0)


def test_one_proposal_never_advances_by_timeout():
    result = opened_council()
    result = transition(result, "s-product", "propose", {"text": "p"}, now=1100.0)
    with pytest.raises(GovernanceError, match="QUORUM_NOT_REACHED"):
        transition(result, "root", "advance", {}, now=99999.0)


def test_a_round_the_server_never_timestamped_needs_every_seat():
    result = council_bound()
    for role in ("product", "technical"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1e9)
    with pytest.raises(GovernanceError, match="ROUND_NOT_OPENED"):
        transition(result, "root", "advance", {}, now=1e9)


def test_the_seat_timeout_limit_drives_the_quorum_clock():
    result = opened_council()
    result["limits"]["council_seat_timeout_seconds"] = 10
    result = transition(result, "s-product", "propose", {"text": "p"}, now=1001.0)
    result = transition(result, "s-technical", "propose", {"text": "t"}, now=1011.0)
    assert result["phase"] == "debate"
    assert result["dissents"][0]["detail"] == "no submission within 10s"


def test_decide_at_quorum_records_the_absent_seat_as_a_dissent():
    result = opened_council()
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1100.0)
    assert result["timing"]["debate_opened_at"] == 1100.0
    result = transition(result, "s-product", "discuss", {"text": "agree"}, now=1200.0)
    result = transition(
        result, "s-technical", "discuss", {"text": "no", "objection": True}, now=1200.0
    )
    resolutions = {"discussion-technical": "kept"}
    with pytest.raises(GovernanceError, match="SEAT_TIMEOUT_PENDING"):
        transition(
            result, "root", "decide", {"summary": "go", "resolutions": resolutions}, now=1500.0
        )
    result = transition(
        result, "root", "decide", {"summary": "go", "resolutions": resolutions}, now=2001.0
    )
    assert result["phase"] == "ready"
    assert result["decision"]["resolutions"] == {
        "discussion-technical": "kept",
        "absent-delivery": "absent: no submission within 900s",
    }
    assert result["absent_seats"] == ["delivery"]
    assert [d["phase"] for d in result["dissents"]] == ["debate"]


def test_decide_with_one_discussion_is_refused_even_after_the_timeout():
    result = opened_council()
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1100.0)
    result = transition(result, "s-product", "discuss", {"text": "agree"}, now=1200.0)
    with pytest.raises(GovernanceError, match="QUORUM_NOT_REACHED"):
        transition(result, "root", "decide", {"summary": "go", "resolutions": {}}, now=1e9)


def test_replace_seat_swaps_the_model_and_clears_its_submissions():
    result = opened_council()
    for role in ("product", "technical"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1100.0)
    replacement = {
        "member_id": "product",
        "route": "xai",
        "provider_family": "xai",
        "account_key": "xai",
        "model": "grok",
    }
    with pytest.raises(GovernanceError, match="only root may replace"):
        transition(result, "s-technical", "replace_seat", replacement)
    with pytest.raises(GovernanceError, match="distinct council families"):
        transition(
            result,
            "root",
            "replace_seat",
            {**replacement, "route": "anthropic-2", "provider_family": "anthropic"},
        )
    with pytest.raises(GovernanceError, match="council seat"):
        transition(result, "root", "replace_seat", {**replacement, "member_id": "dev"})
    result = transition(result, "root", "replace_seat", replacement, now=1200.0)
    seat = result["members"][0]
    assert seat["route"] == "xai" and seat["model"] == "grok" and seat["session_id"] is None
    assert seat["provider_family"] == "xai" and seat["account_key"] == "xai"
    assert result["proposals"] == {"technical": "technical"}
    assert result["phase"] == "blind"
    assert result["seat_replacements"] == [
        {
            "member_id": "product",
            "at": 1200.0,
            "previous": {
                "route": "openai",
                "model": None,
                "provider_family": "openai",
                "session_id": "s-product",
            },
        }
    ]
    with pytest.raises(GovernanceError):
        view(result, "s-product")
    result = transition(result, "root", "reserve", {"member_id": "product", "reservation_id": "r"})
    result = transition(
        result, "root", "bind", {"reservation_id": "r", "session_id": "s-product-2"}
    )
    result = transition(result, "s-product-2", "propose", {"text": "fresh"}, now=1300.0)
    assert result["proposals"] == {"technical": "technical", "product": "fresh"}


def test_replace_seat_clears_a_debate_entry_and_refuses_an_active_or_decided_seat():
    result = opened_council()
    for role in ("product", "technical", "delivery"):
        result = transition(result, "s-" + role, "propose", {"text": role}, now=1100.0)
    result = transition(result, "s-delivery", "discuss", {"text": "agree"}, now=1200.0)
    replacement = {
        "member_id": "delivery",
        "route": "xai",
        "provider_family": "xai",
        "account_key": "xai",
    }
    reserved = transition(
        result, "root", "reserve", {"member_id": "delivery", "reservation_id": "busy"}
    )
    with pytest.raises(GovernanceError, match="member is active"):
        transition(reserved, "root", "replace_seat", replacement)
    result = transition(result, "root", "replace_seat", replacement, now=1300.0)
    assert result["discussion"] == []
    assert "delivery" not in result["proposals"]
    assert result["phase"] == "debate"
    decided = opened_council()
    decided["phase"] = "ready"
    with pytest.raises(GovernanceError, match="before the decision"):
        transition(decided, "root", "replace_seat", replacement)


def grant_payload(**overrides):
    """A well-formed grant payload, overriding single fields."""
    from datetime import UTC, datetime, timedelta

    grant = {
        "id": "release",
        "repos": ["acme/service"],
        "commands": ["git status", "git push", "pytest"],
        "expires_at": (datetime.now(tz=UTC) + timedelta(days=5)).isoformat(),
        "reason": "owner pre-approved this release window",
    }
    grant.update(overrides)
    return {"grant": grant}


def test_the_chair_grants_and_revokes_a_bounded_permission():
    result = transition(state(), "root", "grant_add", grant_payload())

    stored = result["grants"]["release"]
    assert stored["repos"] == ["acme/service"]
    assert stored["commands"] == ["git status", "git push", "pytest"]
    assert stored["granted_by"] == "root"
    assert stored["reason"] == "owner pre-approved this release window"
    assert result["revision"] == 1

    revoked = transition(result, "root", "grant_revoke", {"grant_id": "release"})
    assert revoked["grants"] == {}
    assert revoked["revision"] == 2


def test_only_the_chair_may_grant_or_revoke():
    seated = council_bound()
    with pytest.raises(GovernanceError, match="only root"):
        transition(seated, "s-product", "grant_add", grant_payload())
    granted = transition(seated, "root", "grant_add", grant_payload())
    with pytest.raises(GovernanceError, match="only root"):
        transition(granted, "s-technical", "grant_revoke", {"grant_id": "release"})


def test_revoking_an_unknown_grant_is_refused_rather_than_silently_accepted():
    with pytest.raises(GovernanceError, match="unknown grant"):
        transition(state(), "root", "grant_revoke", {"grant_id": "never-granted"})


@pytest.mark.parametrize(
    "overrides",
    [
        {"expires_at": None},
        {"expires_at": "2030-01-01T00:00:00+00:00"},
        {"repos": []},
        {"commands": ["git push --force"]},
        {"commands": ["rm -rf"]},
        {"reason": ""},
    ],
)
def test_an_unbounded_or_irreversible_grant_is_a_domain_error(overrides):
    """A malformed grant must surface as a governance refusal, not a crash."""
    with pytest.raises(GovernanceError):
        transition(state(), "root", "grant_add", grant_payload(**overrides))


def test_a_grant_cannot_claim_an_authority_its_caller_does_not_have():
    """``granted_by`` comes from the authenticated actor, never from the payload."""
    payload = grant_payload()
    payload["grant"]["granted_by"] = "someone-else"
    with pytest.raises(GovernanceError, match="unknown grant field"):
        transition(state(), "root", "grant_add", payload)


def test_the_grant_budget_is_bounded():
    result = state()
    for index in range(32):
        result = transition(result, "root", "grant_add", grant_payload(id=f"g{index}"))
    with pytest.raises(GovernanceError, match="budget"):
        transition(result, "root", "grant_add", grant_payload(id="one-too-many"))
    # Replacing an existing grant stays possible at the ceiling.
    assert "g0" in transition(result, "root", "grant_add", grant_payload(id="g0"))["grants"]
