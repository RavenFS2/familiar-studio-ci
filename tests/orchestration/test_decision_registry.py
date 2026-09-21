"""An unanswered question blocks the branch that needs it, not the project."""

import pytest

from omnigent.orchestration.decision_registry import (
    ANSWERED,
    OPEN,
    WITHDRAWN,
    DecisionError,
    answer_decision,
    blocking_decisions,
    open_decision,
    withdraw_decision,
)


def opened(decisions=None, **overrides):
    fields = {
        "question": "Which payment provider may we charge?",
        "responsible": "user",
        "blocks": ["checkout"],
        "draft_message": "We need the provider before checkout can be built.",
        "opened_at": 1000.0,
    }
    fields.update(overrides)
    return open_decision(decisions if decisions is not None else {}, **fields)


def test_an_opened_decision_records_the_question_and_who_owes_the_answer():
    decision_id, item = opened()
    assert decision_id == "decision-1"
    assert item == {
        "id": "decision-1",
        "question": "Which payment provider may we charge?",
        "responsible": "user",
        "status": OPEN,
        "answer": None,
        "blocks": ["checkout"],
        "draft_message": "We need the provider before checkout can be built.",
        "opened_at": 1000.0,
        "resolved_at": None,
    }


def test_ids_are_unique_and_a_caller_may_supply_its_own():
    first_id, first = opened()
    second_id, second = opened({first_id: first})
    assert second_id == "decision-2"
    explicit_id, _item = opened({first_id: first, second_id: second}, decision_id="pricing")
    assert explicit_id == "pricing"
    with pytest.raises(DecisionError, match="already exists"):
        opened({"pricing": _item}, decision_id="pricing")


def test_answering_records_the_answer_and_stops_blocking():
    decision_id, item = opened()
    registry = {decision_id: item}
    assert blocking_decisions(registry) == {"checkout": decision_id}
    answered = answer_decision(registry, decision_id, "Stripe only", resolved_at=2000.0)
    assert answered["status"] == ANSWERED
    assert answered["answer"] == "Stripe only"
    assert answered["resolved_at"] == 2000.0
    assert answered["blocks"] == ["checkout"]
    assert blocking_decisions({decision_id: answered}) == {}


def test_withdrawing_stops_blocking_without_inventing_an_answer():
    decision_id, item = opened()
    withdrawn = withdraw_decision({decision_id: item}, decision_id, resolved_at=2000.0)
    assert withdrawn["status"] == WITHDRAWN
    assert withdrawn["answer"] is None
    assert withdrawn["resolved_at"] == 2000.0
    assert blocking_decisions({decision_id: withdrawn}) == {}


def test_a_resolved_decision_cannot_be_resolved_again():
    decision_id, item = opened()
    answered = answer_decision({decision_id: item}, decision_id, "Stripe", resolved_at=2000.0)
    registry = {decision_id: answered}
    with pytest.raises(DecisionError, match="already resolved"):
        answer_decision(registry, decision_id, "PayPal", resolved_at=3000.0)
    with pytest.raises(DecisionError, match="already resolved"):
        withdraw_decision(registry, decision_id, resolved_at=3000.0)
    with pytest.raises(DecisionError, match="unknown decision"):
        answer_decision(registry, "ghost", "anything", resolved_at=3000.0)


def test_several_open_decisions_report_every_blocked_node():
    first_id, first = opened(blocks=["checkout", "billing"])
    second_id, second = opened({first_id: first}, blocks=["deploy"])
    third_id, third = opened({first_id: first, second_id: second}, blocks=[])
    registry = {first_id: first, second_id: second, third_id: third}
    assert blocking_decisions(registry) == {
        "checkout": first_id,
        "billing": first_id,
        "deploy": second_id,
    }


def test_a_question_with_no_blocked_node_holds_nothing_up():
    """Asking is allowed to be cheap: a question that blocks nothing still gets asked."""
    decision_id, item = opened(blocks=[])
    assert item["blocks"] == []
    assert blocking_decisions({decision_id: item}) == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {"question": ""},
        {"question": 4},
        {"question": "q" * 4001},
        {"responsible": ""},
        {"responsible": None},
        {"blocks": "checkout"},
        {"blocks": ["checkout", "checkout"]},
        {"blocks": [""]},
        {"blocks": [4]},
        {"blocks": ["n"] * 101},
        {"draft_message": 4},
        {"draft_message": "d" * 4001},
        {"opened_at": "now"},
        {"opened_at": None},
        {"decision_id": ""},
        {"decision_id": 4},
    ],
)
def test_malformed_decisions_are_refused(overrides):
    with pytest.raises(DecisionError):
        opened(**overrides)


def test_an_answer_must_be_bounded_text():
    decision_id, item = opened()
    for answer in ("", 4, None, "a" * 4001):
        with pytest.raises(DecisionError, match="answer"):
            answer_decision({decision_id: item}, decision_id, answer, resolved_at=2000.0)


def test_a_draft_message_is_optional():
    _decision_id, item = opened(draft_message=None)
    assert item["draft_message"] is None


@pytest.mark.parametrize("registry", [None, {"a": "not an item"}, {"a": {"status": "open"}}, 4])
def test_unreadable_registries_block_nothing_rather_than_everything(registry):
    """A malformed entry names no node, so it can hold no node up."""
    assert blocking_decisions(registry) == {}
