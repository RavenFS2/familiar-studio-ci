import json
from types import SimpleNamespace

import httpx
import pytest

from omnigent.runner.project_governance import execute_manage
from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec


def test_preflight_accepts_provider_local_model_spelling(monkeypatch):
    from omnigent import model_catalog
    from omnigent.runtime.project_preflight import preflight_routes

    monkeypatch.setattr(
        model_catalog,
        "catalog_for_spec",
        lambda s, **kwargs: {
            "worker": {
                "verified": True,
                "ready": True,
                "models": [{"id": "databricks-claude-test"}],
            }
        },
    )
    monkeypatch.setattr(
        model_catalog, "resolve_model_provider", lambda s, h: SimpleNamespace(kind="databricks")
    )
    facts = preflight_routes(
        {"worker": {"model": "claude-test", "harness": "claude", "provider": "gateway"}}
    )
    assert facts["worker"]["readiness"]["status"] == "verified_catalog"


def test_preflight_does_not_probe_unrequested_brain(monkeypatch):
    from omnigent import model_catalog
    from omnigent.runtime.project_preflight import preflight_routes

    calls = []
    monkeypatch.setattr(
        model_catalog, "catalog_for_spec", lambda s, **kwargs: calls.append(kwargs) or {}
    )
    preflight_routes({"worker": {"model": "gpt-test", "harness": "codex", "provider": ""}})
    assert calls == [{"include_self": False}]


def test_targeted_catalog_probes_only_selected_harness(monkeypatch):
    from omnigent import model_catalog
    from omnigent.onboarding import harness_readiness

    probed = []
    listed = []
    monkeypatch.setattr(
        harness_readiness, "_harness_availability", lambda h: probed.append(h) or True
    )
    monkeypatch.setattr(
        model_catalog, "_worker_row", lambda s, **kwargs: listed.append(s.name) or {}
    )
    model_catalog.catalog_for_spec(spec(), include_self=False)
    assert probed == ["pi"]
    assert listed == ["worker"]


def spec():
    return AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name="worker",
                executor=ExecutorSpec(model="qwen3.8-test", config={"harness": "pi"}),
            )
        ],
    )


@pytest.mark.asyncio
async def test_preflight_reports_host_facts_without_claiming_inference(monkeypatch):
    from omnigent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "catalog_for_spec",
        lambda s, **kwargs: {
            "worker": {
                "ready": False,
                "authenticated": False,
                "installed": True,
                "verified": False,
                "source": "none",
                "models": [],
                "note": "needs auth",
            }
        },
    )
    result = json.loads(
        await execute_manage(
            {"action": "preflight"},
            server_client=object(),
            conversation_id="root",
            agent_spec=spec(),
        )
    )
    assert result["routes"]["worker"]["readiness"]["authenticated"] is False
    assert result["routes"]["worker"]["provider_family"] == "qwen"
    assert result["routes"]["worker"]["readiness"]["inference_verified"] is False


@pytest.mark.asyncio
async def test_preflight_does_not_convert_unknown_auth_to_ready(monkeypatch):
    from omnigent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "catalog_for_spec",
        lambda s, **kwargs: {
            "worker": {
                "ready": True,
                "authenticated": None,
                "installed": True,
                "verified": False,
                "source": "static",
                "models": [{"id": "qwen3.8-test"}],
            }
        },
    )
    result = json.loads(
        await execute_manage(
            {"action": "preflight"},
            server_client=object(),
            conversation_id="root",
            agent_spec=spec(),
        )
    )
    assert result["routes"]["worker"]["readiness"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_preflight_filters_selected_routes_and_rejects_invented_names(monkeypatch):
    calls = []
    from omnigent import model_catalog

    monkeypatch.setattr(
        model_catalog, "catalog_for_spec", lambda s, **kwargs: calls.append(s) or {}
    )
    result = json.loads(
        await execute_manage(
            {"action": "preflight", "payload": {"routes": ["foreign"]}},
            server_client=object(),
            conversation_id="root",
            agent_spec=spec(),
        )
    )
    assert "error" in result
    assert calls == []


def test_compact_member_guidance_uses_event_wait_and_server_time():
    from omnigent.runner.project_governance import _member_prompt

    text = _member_prompt(
        {
            "root_session_id": "root",
            "revision": 1,
            "phase": "ready",
            "passport": {},
            "timing": {"started_at": 100, "deadline_at": 200},
        },
        {"id": "manager", "role": "manager", "charter": "Delegate", "scope": ".", "memory": []},
        "work",
    )
    assert "wait_seconds=60" in text
    assert "deadline_at" in text
    assert "server_time" in text


@pytest.mark.parametrize(
    "model,family",
    [
        ("qwen3.8-max", "qwen"),
        ("GLM5-test", "zhipu"),
        ("unknownqwen3", "unknown"),
        ("gpt-qwen3-test", "unknown"),
    ],
)
def test_versioned_family_tokens_still_reject_ambiguity(model, family):
    from omnigent.runtime.project_routes import configured_model_family

    assert configured_model_family(model) == family


@pytest.mark.asyncio
async def test_known_unavailable_dispatch_never_reserves_or_spawns(monkeypatch):
    from omnigent.runner import project_governance as runner

    requests = []

    def handler(request):
        requests.append(request.method)
        return httpx.Response(
            200,
            json={
                "root_session_id": "root",
                "revision": 1,
                "members": [
                    {
                        "id": "product",
                        "route": "worker",
                        "model": "gpt-test",
                        "harness": "codex",
                        "provider": "",
                    }
                ],
            },
        )

    monkeypatch.setattr(
        runner,
        "preflight_routes",
        lambda routes: {
            "worker": {"readiness": {"status": "unavailable", "authenticated": False}}
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await runner.execute_delegate(
                {"member_id": "product", "input": "propose", "expected_revision": 1},
                server_client=client,
                conversation_id="root",
            )
        )
    assert result["budget_consumed"] is False
    assert result["bound"] is False
    assert requests == ["GET"]
