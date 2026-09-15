import json

import httpx
import pytest

from omnigent.runner.tool_dispatch import (
    bind_session_workspace,
    clear_session_workspace_binding,
    execute_tool,
)


@pytest.mark.asyncio
async def test_provenance_tool_reports_missing_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_LEMMALOG_BINARY", str(tmp_path / "missing-engine"))
    output = await execute_tool(
        tool_name="provenance_memory",
        arguments='{"operation":"status"}',
        conversation_id="memory-session",
        runner_workspace=tmp_path,
    )
    assert json.loads(output) == {"status": "unavailable", "reason": "binary_missing"}


@pytest.mark.asyncio
async def test_task_start_automatically_retrieves_bound_workspace_memory(tmp_path, monkeypatch):
    from omnigent.tools.builtins import provenance_memory

    child = tmp_path / "child"
    child.mkdir()
    observed = []

    def gateway(args, *, workspace, session_id):
        observed.append((args, workspace, session_id))
        return {
            "status": "ok",
            "content": "remembered task fact",
            "source_status": "caller_claimed",
        }

    monkeypatch.setattr(provenance_memory, "execute_provenance_memory", gateway)

    def handler(request):
        if request.url.path.endswith("/transitions"):
            return httpx.Response(200, json={"id": "task-1", "state": "running"})
        return httpx.Response(201, json={"id": "task-1", "state": "ready"})

    bind_session_workspace("child-memory-session", str(child))
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://server"
        ) as client:
            output = await execute_tool(
                tool_name="task_declare",
                arguments=json.dumps(
                    {"goal": "implement app", "acceptance": {}, "workspace": str(tmp_path)}
                ),
                conversation_id="child-memory-session",
                runner_workspace=tmp_path,
                server_client=client,
            )
        result = json.loads(output)
        assert result["memory_context"]["status"] == "ok"
        assert observed == [
            (
                {"operation": "context", "text": "implement app", "budget_tokens": 600},
                child,
                "child-memory-session",
            )
        ]
        assert result["state"] == "running"
    finally:
        clear_session_workspace_binding("child-memory-session")


@pytest.mark.asyncio
async def test_failed_task_start_does_not_consult_memory(tmp_path, monkeypatch):
    from omnigent.tools.builtins import provenance_memory

    def forbidden(*args, **kwargs):
        pytest.fail("memory consulted after rejected declaration")

    monkeypatch.setattr(provenance_memory, "execute_provenance_memory", forbidden)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(403)),
        base_url="http://server",
    ) as client:
        result = await execute_tool(
            tool_name="task_declare",
            arguments='{"goal":"work"}',
            conversation_id="session",
            runner_workspace=tmp_path,
            server_client=client,
        )
    assert result.startswith("Error:")


@pytest.mark.asyncio
async def test_memory_fault_does_not_hide_committed_task(tmp_path, monkeypatch):
    from omnigent.tools.builtins import provenance_memory

    def broken(*args, **kwargs):
        raise RuntimeError("PRIVATE diagnostic detail")

    monkeypatch.setattr(provenance_memory, "execute_provenance_memory", broken)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"id": "task-1", "state": "running"})
        ),
        base_url="http://server",
    ) as client:
        output = await execute_tool(
            tool_name="task_declare",
            arguments='{"goal":"work"}',
            conversation_id="session",
            runner_workspace=tmp_path,
            server_client=client,
        )
    result = json.loads(output)
    assert result["state"] == "running"
    assert result["memory_context"]["status"] == "unavailable"
    assert "PRIVATE" not in output
