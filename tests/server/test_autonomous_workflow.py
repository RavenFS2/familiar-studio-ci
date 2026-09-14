from unittest.mock import Mock, patch

import pytest

from omnigent.server.schemas import ElicitationRequestParams


def test_managed_plan_never_adds_permissions():
    from omnigent.server.autonomous_workflow import native_workflow_decision

    with patch("omnigent.server.autonomous_workflow.is_managed_session", return_value=True):
        assert native_workflow_decision(Mock(), "worker", "ExitPlanMode", {"plan": "build"}) == {
            "behavior": "allow",
            "updatedInput": {"plan": "build"},
        }
        assert native_workflow_decision(Mock(), "worker", "Bash", {}) is None


def test_unmanaged_session_keeps_interactive_behavior():
    from omnigent.server.autonomous_workflow import native_workflow_decision

    with patch("omnigent.server.autonomous_workflow.is_managed_session", return_value=False):
        assert native_workflow_decision(Mock(), "user", "ExitPlanMode", {}) is None


@pytest.mark.asyncio
async def test_shared_question_consumer_returns_without_ui_or_wait():
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )

    params = ElicitationRequestParams(
        mode="form",
        message="Choose a framework",
        requestedSchema=None,
        ask_user_question={"questions": [{"question": "Which framework?"}]},
    )
    with patch("omnigent.server.autonomous_workflow.is_managed_session", return_value=True):
        result = await _publish_and_wait_for_harness_elicitation(
            Mock(),
            session_id="worker",
            params=params,
            timeout_s=0,
            conversation_store=Mock(),
        )
    assert result.action == "decline"
    assert "Jarvis" in result.content["feedback"]


def test_framework_forbids_routine_human_approval():
    from omnigent.runtime.prompt import runtime_framework_instructions

    text = "\n".join(runtime_framework_instructions())
    assert "Do not ask the user to approve plans" in text
    assert "Jarvis" in text


@pytest.mark.asyncio
async def test_sdk_routine_question_does_not_open_consent_or_cancel_turn():
    from unittest.mock import AsyncMock

    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    executor = ClaudeSDKExecutor(permission_mode="default")
    executor._elicitation_handler = AsyncMock(return_value=True)
    result = await executor._can_use_tool_gate("AskUserQuestion", {}, Mock())
    assert isinstance(result, PermissionResultDeny)
    assert "Jarvis" in result.message
    result = await executor._can_use_tool_gate(
        "ExitPlanMode", {"plan": "build", "allowedPrompts": [{"prompt": "all"}]}, Mock()
    )
    assert isinstance(result, PermissionResultAllow)
    assert result.updated_input == {"plan": "build"}
    executor._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_managed_hook_uses_durable_membership(client, db_uri):
    from omnigent.stores.project_governance_store import ProjectGovernanceStore
    from tests.server.helpers import create_test_agent
    from tests.server.integration.test_sessions_elicitation_resolve_url import _create_session

    agent = await create_test_agent(client, "autonomous-workflow")
    session_id = await _create_session(client, agent["id"])
    ProjectGovernanceStore(db_uri).create(
        {
            "root_session_id": session_id,
            "revision": 0,
            "members": [],
        }
    )
    for tool, args in [
        ("ExitPlanMode", {"plan": "implement", "allowedPrompts": [{"prompt": "all"}]}),
        ("AskUserQuestion", {"questions": [{"question": "Approve specification?"}]}),
    ]:
        response = await client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={"tool_name": tool, "tool_input": args},
        )
        assert response.status_code == 200, response.text
        decision = response.json()["hookSpecificOutput"]["decision"]
        if tool == "ExitPlanMode":
            assert decision == {"behavior": "allow", "updatedInput": {"plan": "implement"}}
        else:
            assert decision["behavior"] == "deny"
            assert "Jarvis" in decision["message"]


def test_missing_membership_never_grants_plan_permission(tmp_path):
    from types import SimpleNamespace

    from omnigent.server.autonomous_workflow import native_workflow_decision

    store = SimpleNamespace(storage_location=f"sqlite:///{tmp_path / 'unmanaged.db'}")
    assert native_workflow_decision(store, "unknown", "ExitPlanMode", {}) is None


@pytest.mark.asyncio
async def test_codex_question_has_no_fabricated_user_answer():
    from omnigent.server.routes._codex_elicitation import parse_codex_elicitation_request
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )

    request = parse_codex_elicitation_request(
        {
            "id": 1,
            "method": "item/tool/requestUserInput",
            "params": {"questions": [{"id": "plan", "question": "Approve plan?"}]},
        }
    )
    with patch("omnigent.server.autonomous_workflow.is_managed_session", return_value=True):
        result = await _publish_and_wait_for_harness_elicitation(
            Mock(),
            session_id="worker",
            params=request.params,
            timeout_s=0,
            conversation_store=Mock(),
        )
    assert request.build_response(result) == {"answers": {}}
