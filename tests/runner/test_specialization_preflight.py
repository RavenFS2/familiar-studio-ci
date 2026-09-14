import json

import httpx

from omnigent.orchestration.specializations import resolve_profile
from omnigent.runner.project_governance import execute_delegate, execute_manage
from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec


async def test_missing_tools_stop_before_reservation_and_child_launch():
    worker = AgentSpec(
        spec_version=1, name="worker", executor=ExecutorSpec(config={"harness": "codex"})
    )
    root = AgentSpec(spec_version=1, sub_agents=[worker])
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET", "failure must not reserve or launch"
        return httpx.Response(
            200,
            json={
                "root_session_id": "root",
                "members": [
                    {
                        "id": "designer",
                        "route": "worker",
                        "specialization": resolve_profile("design.ui").snapshot(),
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_delegate(
                {"member_id": "designer", "input": "Design a page", "expected_revision": 0},
                server_client=client,
                conversation_id="root",
                agent_spec=root,
            )
        )
    assert "missing_dependency" in result["error"]
    assert result["bound"] is False
    assert calls == [("GET", "/v1/project-governance/root")]


async def test_catalog_exposes_global_profiles_without_network_or_credentials():
    async with httpx.AsyncClient(base_url="http://server") as client:
        result = json.loads(
            await execute_manage(
                {"action": "catalog"},
                server_client=client,
                conversation_id="root",
                agent_spec=AgentSpec(spec_version=1),
            )
        )
    assert "design.ui" in result["specializations"]
    assert result["specialization_routes"] == {}
    assert "not a live" in result["provenance"]
