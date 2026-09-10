"""Jarvis pins and bounded server tool transport."""

import json
from unittest.mock import AsyncMock

import pytest

from omnigent.jarvis_spec import JARVIS_MODEL, JARVIS_PROMPT, build_jarvis_spec, validate_council
from omnigent.runner.jarvis import execute_manage
from omnigent.tools.builtins.jarvis import JarvisManageTool


def test_manage_schema_exposes_action_payloads_without_global_requirements():
    schema = JarvisManageTool().get_schema()["function"]
    payload = schema["parameters"]["properties"]["payload"]
    fields = payload.get("properties", {})
    expected = {"text", "session_id", "event_id", "title", "message", "workspace", "host_id"}
    assert expected <= fields.keys()
    assert all(fields[name]["type"] == "string" for name in expected)
    assert "remember" in fields["text"]["description"]
    assert "payload.text" in schema["description"]
    assert all(
        action in fields["session_id"]["description"]
        for action in (
            "read_project",
            "send",
            "track",
            "untrack",
        )
    )
    assert schema["parameters"]["required"] == ["action"]
    assert not payload.get("required")
    assert payload["additionalProperties"] is True


def test_prompt_memory_example_matches_exposed_payload_field():
    examples = [
        json.loads(line) for line in JARVIS_PROMPT.splitlines() if line.startswith('{"action"')
    ]
    memory = next((example for example in examples if example.get("action") == "remember"), None)
    assert memory is not None
    assert isinstance(memory["payload"]["text"], str) and memory["payload"]["text"]
    fields = JarvisManageTool().get_schema()["function"]["parameters"]["properties"]["payload"][
        "properties"
    ]
    assert set(memory["payload"]) <= fields.keys()
    assert "payload.text" in JARVIS_PROMPT


@pytest.mark.asyncio
async def test_remember_transports_documented_text_without_renaming():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = '{"memory":[{"text":"Concise reports"}]}'
    args = {"action": "remember", "payload": {"text": "Concise reports"}}
    result = await execute_manage(args, server_client=client, conversation_id="jarvis")
    assert json.loads(result)["memory"][0]["text"] == "Concise reports"
    assert client.post.call_args.args == ("/v1/jarvis/jarvis/manage",)
    assert client.post.call_args.kwargs["json"] == args


def test_jarvis_pins_exact_model_without_auto_routing():
    spec = build_jarvis_spec()
    assert spec["executor"]["model"] == JARVIS_MODEL == "claude-fable-5-1"
    assert spec["executor"]["config"]["harness"] == "claude-sdk"
    assert "smart_routing_harness" not in spec["executor"]["config"]
    assert spec.get("spawn", False) is False


def test_seed_is_parseable_and_identical_across_restarts(tmp_path):
    import io
    import tarfile
    from unittest.mock import Mock, patch

    from omnigent.server.app import _ensure_jarvis_agent
    from omnigent.spec import parse

    with patch("omnigent.server.app._ensure_builtin_agent") as seed:
        _ensure_jarvis_agent(Mock(), Mock(), Mock())
        _ensure_jarvis_agent(Mock(), Mock(), Mock())
    first, second = [call.kwargs["bundle_bytes"] for call in seed.call_args_list]
    assert first == second
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as bundle:
        bundle.extractall(tmp_path, filter="data")
    parsed = parse(tmp_path)
    assert parsed.executor.model == "claude-fable-5-1"
    assert any(tool.name == "jarvis_manage" for tool in parsed.tools.builtins)


def test_council_rejects_wrong_model_or_missing_seat():
    members = [
        {"role": "product", "model": "claude-opus-5[1m]"},
        {"role": "technical", "model": "gpt-5.6-sol"},
        {"role": "delivery", "model": "grok-4.6"},
    ]
    validate_council(members)
    with pytest.raises(ValueError, match="council"):
        validate_council(members[:-1])
    members[0]["model"] = "claude-fable-5-1"
    with pytest.raises(ValueError, match="council"):
        validate_council(members)


@pytest.mark.asyncio
async def test_project_tool_uses_own_session_and_server_creation():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = '{"session_id":"project"}'
    result = await execute_manage(
        {
            "action": "create_project",
            "payload": {"title": "Demo", "message": "Build", "workspace": "/tmp/demo"},
        },
        server_client=client,
        conversation_id="jarvis",
    )
    assert json.loads(result)["session_id"] == "project"
    assert client.post.call_args.args == ("/v1/jarvis/jarvis/projects",)


@pytest.mark.asyncio
async def test_tool_refuses_without_session_or_server():
    assert "error" in json.loads(
        await execute_manage(
            {"action": "status"},
            server_client=None,
            conversation_id=None,
        )
    )
