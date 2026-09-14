"""Tests for the startup-governance attachment.

The point of the end-to-end cases is that the runtime reaches the real
kernels: they build the gate from :data:`DEFAULT_BINDINGS` verbatim and
feed it the tool-call event a chair's write actually produces. A stand-in
kernel would prove nothing here — an import that no path exercises is the
failure this whole slice exists to end.
"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from omnigent.policies.builtins.governance_kernels import (
    DEFAULT_GOVERNANCE_STATE_KEY,
    governance_kernels_policy,
)
from omnigent.policies.builtins.startup_governance import (
    DEFAULT_BINDINGS,
    NOT_A_STAGE_DOCUMENT,
    STAGE_DOCUMENT_EDITED_IN_PLACE,
    STAGE_DOCUMENTS,
    UNVALIDATED_EDIT,
    judge_stage_document,
    judge_stage_edit,
    stage_kind,
)
from omnigent.policies.schema import PolicyEvent

# ── Documents, taken from the checker's own contract ─────────────────


def _fingerprint(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "intent": "talk",
        "complexity": "low",
        "risk": "low",
        "novelty": "low",
        "requires_mutation": False,
        "external_effects": False,
        "parallelizable": False,
        "expected_artifacts": [],
    }
    base.update(overrides)
    return base


def _blueprint(effort: str = "high") -> dict[str, object]:
    return {
        "blueprint_id": "bp-1",
        "version": 1,
        "parent_version": None,
        "tier": "orchestrated_project",
        "roster": [
            {
                "agent_name": "dev-1",
                "role_key": "developer",
                "provider_family": "openai",
                "mutation_class": "source",
                "scope": "src/dev-1",
                "effort": effort,
                "reason": "writer",
                "evaluative": False,
            }
        ],
        "review_bindings": [],
    }


def _write_event(path: str, content: str) -> PolicyEvent:
    return cast(
        PolicyEvent,
        {
            "type": "tool_call",
            "target": "sys_os_write",
            "data": {"name": "sys_os_write", "arguments": {"path": path, "content": content}},
            "context": {"actor": {}, "usage": {}, "labels": {}},
            "session_state": {},
        },
    )


def _edit_event(path: str) -> PolicyEvent:
    return cast(
        PolicyEvent,
        {
            "type": "tool_call",
            "target": "sys_os_edit",
            "data": {
                "name": "sys_os_edit",
                "arguments": {"path": path, "oldText": "a", "newText": "b"},
            },
            "context": {"actor": {}, "usage": {}, "labels": {}},
            "session_state": {},
        },
    )


def _gate(**overrides: Any) -> Any:  # type: ignore[explicit-any]
    params: dict[str, Any] = {  # type: ignore[explicit-any]
        "kernels": DEFAULT_BINDINGS,
        "report_only": False,
    }
    params.update(overrides)
    return governance_kernels_policy(**params)


# ── Which writes are stage artifacts ─────────────────────────────────


@pytest.mark.parametrize("name", sorted(STAGE_DOCUMENTS))
def test_every_declared_artifact_is_recognised(name: str) -> None:
    assert stage_kind(f".fs-council/{name}") == STAGE_DOCUMENTS[name]


def test_an_absolute_windows_path_is_recognised() -> None:
    assert stage_kind(r"C:\work\repo\.fs-council\blueprint.json") == "team_blueprint"


def test_a_stage_name_outside_the_council_directory_is_not_a_stage_document() -> None:
    """The council's receipts live in one directory by contract."""
    assert stage_kind("notes/blueprint.json") is None


def test_an_unknown_name_inside_the_directory_is_not_a_stage_document() -> None:
    assert stage_kind(".fs-council/scratch.json") is None


def test_a_non_string_path_is_not_a_stage_document() -> None:
    assert stage_kind(None) is None
    assert stage_kind(17) is None


# ── The adapter's own verdicts ───────────────────────────────────────


def test_a_valid_fingerprint_passes() -> None:
    decision = judge_stage_document(
        path=".fs-council/fingerprint.json",
        content=json.dumps(_fingerprint()),
    )
    assert decision.outcome == "VALID"
    assert decision.kind == "fingerprint"


def test_a_forbidden_effort_is_rejected_with_the_kernel_s_own_reason() -> None:
    decision = judge_stage_document(
        path=".fs-council/blueprint.json",
        content=json.dumps(_blueprint(effort="max")),
    )
    assert decision.outcome == "INVALID"
    assert "FORBIDDEN_EFFORT" in decision.reason_codes


def test_bytes_that_are_not_json_are_malformed_not_ignored() -> None:
    decision = judge_stage_document(path=".fs-council/blueprint.json", content="not json")
    assert decision.outcome == "MALFORMED"


def test_a_non_string_content_is_malformed() -> None:
    decision = judge_stage_document(path=".fs-council/blueprint.json", content=None)
    assert decision.outcome == "MALFORMED"


def test_an_ordinary_write_is_not_judged() -> None:
    decision = judge_stage_document(path="src/main.py", content="print()")
    assert decision.outcome == NOT_A_STAGE_DOCUMENT
    assert decision.kind is None


def test_editing_a_stage_artifact_is_refused() -> None:
    decision = judge_stage_edit(path=".fs-council/blueprint.json")
    assert decision.outcome == UNVALIDATED_EDIT
    assert decision.reason_codes == (STAGE_DOCUMENT_EDITED_IN_PLACE,)


def test_editing_an_ordinary_file_is_not_judged() -> None:
    assert judge_stage_edit(path="src/main.py").outcome == NOT_A_STAGE_DOCUMENT


# ── End to end: the gate the bundle declares, on the real kernels ────


def test_the_default_bindings_build_a_working_gate() -> None:
    """A malformed declaration must fail when the spec loads, not later."""
    assert _gate() is not None


def test_an_invalid_blueprint_cannot_be_written() -> None:
    response = _gate()(_write_event(".fs-council/blueprint.json", json.dumps(_blueprint("max"))))
    assert response["result"] == "DENY"


def test_a_valid_fingerprint_is_allowed_through() -> None:
    response = _gate()(
        _write_event(".fs-council/fingerprint.json", json.dumps(_fingerprint())),
    )
    assert response["result"] == "ALLOW"


def test_an_unparseable_stage_artifact_cannot_be_written() -> None:
    response = _gate()(_write_event(".fs-council/startup-chain.json", "{"))
    assert response["result"] == "DENY"


def test_editing_a_stage_artifact_asks_rather_than_passing() -> None:
    response = _gate()(_edit_event(".fs-council/blueprint.json"))
    assert response["result"] == "ASK"


def test_an_ordinary_write_is_untouched() -> None:
    response = _gate()(_write_event("src/main.py", "print()"))
    assert response["result"] == "ALLOW"


def test_report_only_records_the_denial_it_would_have_made() -> None:
    """The safe way to watch the gate before it bites."""
    response = _gate(report_only=True)(
        _write_event(".fs-council/blueprint.json", json.dumps(_blueprint("max"))),
    )
    assert response["result"] == "ALLOW"
    updates = response.get("state_updates") or []
    assert len(updates) == 1
    recorded = updates[0]
    assert recorded["key"] == DEFAULT_GOVERNANCE_STATE_KEY
    assert "DENY" in json.dumps(recorded["value"])
