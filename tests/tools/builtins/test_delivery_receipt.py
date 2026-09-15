"""Schema and registry tests for the ``delivery_receipt`` builtin (FS-OMNI-12)."""

from __future__ import annotations

from omnigent.tools.builtins import (
    BUILTIN_NAMES,
    INSTANTIABLE_BUILTINS,
    get_builtin_tool,
)
from omnigent.tools.builtins.delivery_receipt import DeliveryReceiptTool


def test_registered_as_instantiable_builtin() -> None:
    assert "delivery_receipt" in BUILTIN_NAMES
    assert "delivery_receipt" in INSTANTIABLE_BUILTINS
    tool = get_builtin_tool("delivery_receipt", {})
    assert isinstance(tool, DeliveryReceiptTool)


def test_schema_mirrors_the_rest_request_body() -> None:
    schema = DeliveryReceiptTool().get_schema()
    assert schema["type"] == "function"
    function = schema["function"]
    assert function["name"] == "delivery_receipt"
    parameters = function["parameters"]
    assert parameters["additionalProperties"] is False
    assert set(parameters["required"]) == {
        "implementer_conversation_id",
        "reviewer_conversation_id",
        "artifacts",
        "candidate_digest",
        "self_check_evidence",
        "review",
        "current_target_digest",
    }
    review = parameters["properties"]["review"]
    assert set(review["required"]) == {
        "reviewed_candidate_digest",
        "reviewed_target_digest",
        "verdict",
        "review_evidence",
        "pre_tree_digest",
        "post_tree_digest",
    }
    assert review["additionalProperties"] is False
    artifact_items = parameters["properties"]["artifacts"]["items"]
    assert set(artifact_items["required"]) == {"path", "sha256", "size_bytes"}
    # The tool is a report, not an actuator: nothing in the schema can name
    # a merge target to mutate or an identity to impersonate.
    assert "identity" not in str(parameters["properties"]).lower()


def test_description_states_server_resolved_identity() -> None:
    text = DeliveryReceiptTool.description()
    assert "server resolves" in text.lower()
    assert "immutab" in text.lower()
