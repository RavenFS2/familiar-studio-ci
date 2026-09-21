"""Resolve workflow interaction without granting execution permissions."""

from typing import Any

from omnigent.runtime.autonomous_workflow import workflow_tool_decision
from omnigent.server.schemas import ElicitationRequestParams
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.project_governance_store import ProjectGovernanceStore


def is_managed_session(store: ConversationStore | None, session_id: str) -> bool:
    """Use durable membership, never a worker-supplied autonomy flag."""
    return (
        store is not None
        and ProjectGovernanceStore(store.storage_location).get_for_session(session_id) is not None
    )


def native_workflow_decision(
    store: ConversationStore | None,
    session_id: str,
    tool_name: str,
    tool_input: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Leave plan mode without allowing commands or changing permission mode."""
    if tool_name not in {"ExitPlanMode", "AskUserQuestion"}:
        return None
    if not is_managed_session(store, session_id):
        return None
    return workflow_tool_decision(tool_name, tool_input)


def is_internal_question(
    store: ConversationStore | None,
    session_id: str,
    params: ElicitationRequestParams,
    tool_name: str | None,
) -> bool:
    """Recognize structured question transports, never ordinary policy ASK."""
    extras = params.model_extra or {}
    is_question = tool_name == "AskUserQuestion" or isinstance(
        extras.get("ask_user_question"), dict
    )
    return is_question and is_managed_session(store, session_id)
