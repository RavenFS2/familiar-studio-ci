"""Generic session routes must preserve the permanent Jarvis identity."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from omnigent.jarvis_spec import JARVIS_MODEL
from tests.server.routes.test_sessions_switch_agent import (
    _BUILTIN_CLAUDE,
    _CURRENT,
    _AgentStore,
    _build_app,
    _conv,
    _ConversationStore,
    _patch_family_helpers,
)

SESSION_ID = "e9f8f58523cec9a57d3bdf93be543e8c"


@pytest.fixture
def session_app(monkeypatch):
    conversations = _ConversationStore({SESSION_ID: _conv()})
    agents = _AgentStore({_CURRENT.id: _CURRENT, _BUILTIN_CLAUDE.id: _BUILTIN_CLAUDE})
    _patch_family_helpers(monkeypatch, same_family=True, native=True, labels={})
    app = _build_app(conversations, agents)
    app.state.jarvis_store = SimpleNamespace(is_jarvis_session=Mock(return_value=True))
    return app, conversations


@pytest.mark.parametrize("permanent", [True, False])
def test_agent_switch_cannot_replace_permanent_manager(session_app, permanent):
    app, conversations = session_app
    app.state.jarvis_store.is_jarvis_session.return_value = permanent
    response = TestClient(app).post(
        f"/v1/sessions/{SESSION_ID}/switch-agent", json={"agent_id": _BUILTIN_CLAUDE.id}
    )
    assert response.status_code == (409 if permanent else 200), response.text
    assert len(conversations.switch_calls) == (0 if permanent else 1)


@pytest.mark.parametrize(
    ("permanent", "model", "expected_status"),
    [(True, "claude-opus-5", 409), (True, JARVIS_MODEL, 202), (False, "claude-opus-5", 202)],
)
def test_external_model_report_obeys_exact_pin(session_app, permanent, model, expected_status):
    app, conversations = session_app
    app.state.jarvis_store.is_jarvis_session.return_value = permanent
    conversations.update_conversation = Mock()
    response = TestClient(app).post(
        f"/v1/sessions/{SESSION_ID}/events",
        json={"type": "external_model_change", "data": {"model": model}},
    )
    assert response.status_code == expected_status, response.text
    assert conversations.update_conversation.call_count == (0 if expected_status == 409 else 1)
