"""A cooled provider lane must move the assignment, not stall or lose the Task."""

from omnigent.orchestration.quota_failover import (
    MALFORMED_FAILOVER_INPUT,
    MEMBER_NOT_COOLED,
    NO_COMPATIBLE_MEMBER,
    REVIEWER_INDEPENDENCE_LOST,
    FailoverPlan,
    Refusal,
    plan_failover,
)


def member(
    member_id, family, *, account=None, scope="src", specialization="backend", role="worker"
):
    return {
        "id": member_id,
        "role": role,
        "provider_family": family,
        "account_key": account or f"subscription:{family}",
        "scope": scope,
        "model": f"{family}-model",
        "route": member_id,
        "specialization": {"id": specialization},
    }


def node(member_id="a", task_id="task-1"):
    return {"id": "api", "member_id": member_id, "task_id": task_id, "state": "queued"}


COOLED = {("anthropic", "subscription:anthropic"): {"state": "exhausted", "until_ts": 10.0}}


def test_cooled_writer_moves_to_a_compatible_member_keeping_task_identity():
    members = [member("a", "anthropic"), member("b", "openai"), member("c", "google")]
    plan = plan_failover(node(), members, COOLED, reviewer_family="google")
    assert isinstance(plan, FailoverPlan)
    assert (plan.node_id, plan.task_id) == ("api", "task-1")
    assert (plan.from_member_id, plan.to_member_id) == ("a", "b")
    assert plan.reason == "exhausted"
    # Deterministic: the same inputs pick the same seat on every process.
    assert plan_failover(node(), list(reversed(members)), COOLED, reviewer_family="google") == plan


def test_an_uncooled_member_is_left_alone():
    members = [member("a", "openai"), member("b", "google")]
    result = plan_failover(node(), members, COOLED, reviewer_family=None)
    assert isinstance(result, Refusal)
    assert result.reason_codes == (MEMBER_NOT_COOLED,)


def test_reviewer_family_collision_is_named_rather_than_silently_accepted():
    # The only free seat shares the reviewer's family: taking it would end
    # independent review, which is never a silent trade.
    members = [member("a", "anthropic"), member("b", "google")]
    result = plan_failover(node(), members, COOLED, reviewer_family="google")
    assert isinstance(result, Refusal)
    assert result.reason_codes == (REVIEWER_INDEPENDENCE_LOST, NO_COMPATIBLE_MEMBER)


def test_incompatible_seats_never_substitute_scope_specialization_or_role():
    members = [
        member("a", "anthropic"),
        member("wrong-scope", "openai", scope="docs"),
        member("wrong-kind", "openai", specialization="design.ui"),
        member("reviewer", "openai", role="quality", scope=""),
        member("unknown-family", "unknown"),
    ]
    result = plan_failover(node(), members, COOLED, reviewer_family=None)
    assert isinstance(result, Refusal)
    assert result.reason_codes == (NO_COMPATIBLE_MEMBER,)


def test_every_alternative_cooled_refuses_instead_of_burning_a_dispatch():
    cooled = {
        ("anthropic", "subscription:anthropic"): {"state": "exhausted"},
        ("openai", "subscription:openai"): {"state": "rate_limited"},
    }
    members = [member("a", "anthropic"), member("b", "openai")]
    result = plan_failover(node(), members, cooled, reviewer_family=None)
    assert isinstance(result, Refusal)
    assert result.reason_codes == (NO_COMPATIBLE_MEMBER,)


def test_unspecialized_writers_match_on_scope_alone():
    members = [
        {**member("a", "anthropic"), "specialization": None},
        {**member("b", "openai"), "specialization": None},
    ]
    plan = plan_failover(node(), members, COOLED, reviewer_family=None)
    assert isinstance(plan, FailoverPlan) and plan.to_member_id == "b"


def test_malformed_input_refuses_rather_than_guessing():
    for bad in ({}, {"id": "api"}, {"id": "api", "member_id": "a"}, node("missing")):
        result = plan_failover(bad, [member("a", "anthropic")], COOLED, reviewer_family=None)
        assert isinstance(result, Refusal)
        assert MALFORMED_FAILOVER_INPUT in result.reason_codes
    assert isinstance(plan_failover(node(), "not-a-roster", COOLED, reviewer_family=None), Refusal)
