"""Selection provenance survives storage and gates real task acceptance."""

import pytest

from omnigent.runner.model_selection import model_selection_refusal
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.task_store import TaskRefusal
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore


@pytest.mark.parametrize(
    ("requested", "observed", "source", "expected"),
    [
        ("gpt-5.6-luna", None, None, "MODEL_SELECTION_UNVERIFIED"),
        ("gpt-5.6-luna", None, "forwarder_mirror", None),
        (None, None, None, None),
        ("gpt-5.6-luna", "gpt-6-astra", "router", "MODEL_SELECTION_MISMATCH"),
        ("databricks-gpt-5-6-luna", "gpt-5.6-luna", "router", None),
    ],
)
def test_selection_refusal_preserves_request_and_observation_semantics(
    requested, observed, source, expected
):
    assert model_selection_refusal(requested, observed, source) == expected


def test_user_pin_and_forwarder_report_have_distinct_durable_provenance(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    store.update_conversation(conv.id, model_override="gpt-5.6-luna")
    store.update_conversation(conv.id, reported_model="gpt-6-astra")
    current = store.get_conversation(conv.id)
    assert current.model_override == "gpt-5.6-luna"
    assert current.reported_model == "gpt-6-astra"
    assert current.model_selection_source == "user_pin"
    assert current.model_observation_source == "forwarder_mirror"


def test_router_cannot_overwrite_a_user_pin(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    store.update_conversation(conv.id, model_override="gpt-5.6-luna")
    with pytest.raises(ValueError, match="user pin"):
        store.update_conversation(
            conv.id, model_override="gpt-6-astra", model_selection_source="router"
        )
    assert store.get_conversation(conv.id).model_override == "gpt-5.6-luna"


@pytest.mark.parametrize("observed", ["gpt-6-astra", "gpt-5.6-terra"])
def test_mismatched_model_cannot_close_task_even_with_a_passing_check(db_uri, observed):
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation()
    conversations.update_conversation(conv.id, model_override="gpt-5.6-luna")
    tasks = SqlAlchemyTaskStore(db_uri)
    task = tasks.create(
        goal="pinned task",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=conv.id,
    )
    tasks.transition(task.id, "ready")
    tasks.transition(task.id, "running")
    tasks.record_check(task.id, outcome="passed", provenance="platform_observed")
    conversations.update_conversation(conv.id, reported_model=observed)
    with pytest.raises(TaskRefusal) as exc:
        tasks.transition(task.id, "succeeded", terminal_reason="passed")
    assert "MODEL_SELECTION_MISMATCH" in exc.value.reason_codes
    assert tasks.get(task.id).state == "running"
    assert conversations.get_conversation(conv.id).reported_model == observed


def test_equivalent_catalog_model_can_close_task(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation()
    conversations.update_conversation(
        conv.id, model_override="databricks-gpt-5-6-luna", reported_model="gpt-5.6-luna"
    )
    tasks = SqlAlchemyTaskStore(db_uri)
    task = tasks.create(
        goal="matching task",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=conv.id,
    )
    tasks.transition(task.id, "ready")
    tasks.transition(task.id, "running")
    tasks.record_check(task.id, outcome="passed", provenance="platform_observed")
    assert tasks.transition(task.id, "succeeded", terminal_reason="passed").state == "succeeded"


@pytest.mark.parametrize("source", ["user_pin", "router"])
@pytest.mark.parametrize("observed", [None, "", "  \t"])
def test_selected_model_requires_observation_before_task_success(db_uri, source, observed):
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation()
    conversations.update_conversation(
        conv.id,
        model_override="gpt-5.6-luna",
        model_selection_source=source,
        reported_model=observed,
    )
    tasks = SqlAlchemyTaskStore(db_uri)
    task = tasks.create(
        goal="selected model",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=conv.id,
    )
    tasks.transition(task.id, "ready")
    tasks.transition(task.id, "running")
    tasks.record_check(task.id, outcome="passed", provenance="platform_observed")
    with pytest.raises(TaskRefusal) as exc:
        tasks.transition(task.id, "succeeded", terminal_reason="passed")
    assert exc.value.reason_codes == ("MODEL_SELECTION_UNVERIFIED",)
    assert tasks.get(task.id).state == "running"
    conversations.update_conversation(conv.id, reported_model="gpt-5.6-luna")
    assert tasks.transition(task.id, "succeeded", terminal_reason="observed").state == "succeeded"
