"""Jarvis pins and bounded server tool transport."""

import json
from unittest.mock import AsyncMock

import httpx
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
    client.post.return_value.text = '{"session_id":"jarvis","memory":[{"text":"Concise reports"}]}'
    args = {"action": "remember", "payload": {"text": "Concise reports"}}
    result = await execute_manage(args, server_client=client, conversation_id="jarvis")
    assert json.loads(result)["ok"] is True
    assert json.loads(result)["action"] == "remember"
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


def test_a_replacement_seat_comes_from_the_catalog_and_keeps_three_families():
    """A silent Grok seat can be re-seated on another family the root agent declares."""
    members = [
        {"role": "product", "model": "claude-opus-5[1m]", "provider_family": "anthropic"},
        {"role": "technical", "model": "gpt-5.6-sol", "provider_family": "openai"},
        {"role": "delivery", "model": "gemini-3", "provider_family": "google"},
    ]
    catalog = {"claude-opus-5[1m]", "gpt-5.6-sol", "grok-4.6", "gemini-3"}
    validate_council(members, allowed_models=catalog)
    with pytest.raises(ValueError, match="catalog"):
        validate_council(members)
    with pytest.raises(ValueError, match="catalog"):
        validate_council(members, allowed_models=catalog - {"gemini-3"})
    members[2] = {"role": "delivery", "model": "gpt-5", "provider_family": "openai"}
    with pytest.raises(ValueError, match="famil"):
        validate_council(members, allowed_models=catalog | {"gpt-5"})
    members[2] = {"role": "delivery", "model": "mystery-9", "provider_family": "unknown"}
    with pytest.raises(ValueError, match="famil"):
        validate_council(members, allowed_models=catalog | {"mystery-9"})
    members[2] = {"role": "product", "model": "grok-4.6", "provider_family": "xai"}
    with pytest.raises(ValueError, match="council"):
        validate_council(members, allowed_models=catalog)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["delivered", "offline", "deferred", "uncertain"])
async def test_send_reports_actual_outcome_without_portfolio_dump(outcome):
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = json.dumps(
        {"outcome": outcome, "jarvis": {"memory": [{"text": "x" * 114000}]}}
    )
    result = await execute_manage(
        {"action": "send", "payload": {"session_id": "project", "message": "continue"}},
        server_client=client,
        conversation_id="jarvis",
    )
    reply = json.loads(result)
    assert len(result) < 2000
    assert reply["outcome"] == outcome
    assert reply["ok"] is (outcome == "delivered")
    assert reply["session_id"] == "project"
    assert reply["execution_verified"] is False
    assert "jarvis" not in reply
    client.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", ["<html>proxy error</html>", "null", "[]", "{}", '{"outcome":"new"}']
)
async def test_send_unknown_reply_is_uncertain_and_not_replayed(body):
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = body
    result = json.loads(
        await execute_manage(
            {"action": "send", "payload": {"session_id": "project", "message": "continue"}},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert result["ok"] is False
    assert result["outcome"] == "uncertain"
    assert "retry" in result["detail"]
    client.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "read_project"])
async def test_evidence_reads_remain_complete(action):
    client = AsyncMock()
    client.post.return_value.status_code = 200
    body = json.dumps({"project": {"evidence": "small complete reply"}, "memory": ["preference"]})
    client.post.return_value.text = body
    assert (
        await execute_manage({"action": action}, server_client=client, conversation_id="jarvis")
        == body
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["remember", "track", "untrack", "acknowledge", "pause", "resume"]
)
async def test_management_ack_does_not_echo_unbounded_state(action):
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = json.dumps({"memory": ["x" * 114000], "session_id": "jarvis"})
    result = await execute_manage(
        {"action": action}, server_client=client, conversation_id="jarvis"
    )
    assert len(result) < 2000
    assert json.loads(result)["ok"] is True


@pytest.mark.asyncio
async def test_large_read_can_be_reassembled_without_loss():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    body = {"project": {"evidence": "Текст\n\t" * 18000}, "memory": ["preference"]}
    client.post.return_value.text = json.dumps(body)
    payload = {"session_id": "project", "response_path": ["project", "evidence"]}
    parts = []
    while payload is not None:
        result = await execute_manage(
            {"action": "read_project", "payload": payload},
            server_client=client,
            conversation_id="jarvis",
        )
        assert len(result) < 16000
        page = json.loads(result)
        parts.append(page["response_page"])
        payload = page["next_payload"]
        assert client.post.call_args.kwargs["json"]["payload"] == {"session_id": "project"}
    assert json.loads("".join(parts)) == body["project"]["evidence"]


@pytest.mark.asyncio
async def test_changed_read_refuses_to_mix_snapshots():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = json.dumps({"memory": ["x" * 30000]})
    first = json.loads(
        await execute_manage(
            {"action": "status"},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    client.post.return_value.text = json.dumps({"memory": ["y" * 30000]})
    second = json.loads(
        await execute_manage(
            {"action": "status", "payload": first["next_payload"]},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert second["error"] == "response_changed"
    assert "response_page" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,payload",
    [
        ("send", {"response_offset": 0}),
        ("remember", {"response_path": []}),
        ("status", {"response_offset": -1}),
        ("status", {"response_offset": True}),
        ("status", {"response_offset": 10}),
        ("status", {"response_path": "project"}),
    ],
)
async def test_invalid_paging_never_dispatches(action, payload):
    client = AsyncMock()
    reply = json.loads(
        await execute_manage(
            {"action": action, "payload": payload},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert "error" in reply
    client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_server_failure_may_follow_mutation_and_is_uncertain(status):
    client = AsyncMock()
    client.post.return_value.status_code = status
    client.post.return_value.text = "projection failed"
    reply = json.loads(
        await execute_manage(
            {"action": "send"},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert reply["ok"] is False
    assert reply["outcome"] == "uncertain"
    client.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["{}", '{"error":"denied"}'])
async def test_empty_or_error_ack_is_not_success(body):
    client = AsyncMock()
    client.post.return_value.status_code = 200
    client.post.return_value.text = body
    reply = json.loads(
        await execute_manage(
            {"action": "remember"},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert reply["ok"] is False


@pytest.mark.asyncio
async def test_clock_changes_do_not_invalidate_unchanged_evidence_pages():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    body = {"project": {"server_time": 1.0, "evidence": "x" * 20000}}
    client.post.return_value.text = json.dumps(body)
    first = json.loads(
        await execute_manage(
            {"action": "read_project"},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    body["project"]["server_time"] = 2.0
    client.post.return_value.text = json.dumps(body)
    second = json.loads(
        await execute_manage(
            {"action": "read_project", "payload": first["next_payload"]},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert second["response_sha256"] == first["response_sha256"]
    assert first["server_time"] == 1.0
    assert second["server_time"] == 2.0


@pytest.mark.asyncio
async def test_transport_timeout_never_replays_mutation():
    client = AsyncMock()
    client.post.side_effect = httpx.ReadTimeout("timeout")
    reply = json.loads(
        await execute_manage(
            {"action": "create_project"},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert reply["outcome"] == "uncertain"
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_evidence_field_named_server_time_is_not_observation_metadata():
    client = AsyncMock()
    client.post.return_value.status_code = 200
    evidence = {"server_time": "artifact field", "text": "report"}
    client.post.return_value.text = json.dumps({"project": {"evidence": evidence}})
    reply = json.loads(
        await execute_manage(
            {"action": "read_project", "payload": {"response_path": ["project", "evidence"]}},
            server_client=client,
            conversation_id="jarvis",
        )
    )
    assert json.loads(reply["response_page"]) == evidence
