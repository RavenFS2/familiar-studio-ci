"""Runtime reachability for the framework-owned ``artifact_manifest`` tool."""

from __future__ import annotations

import json

import pytest

from omnigent.runner.tool_dispatch import (
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _apply_artifact_manifest_gate,
    bind_session_workspace,
    clear_session_workspace_binding,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.tools.builtins.artifact_manifest import build_manifest


def test_artifact_manifest_is_local_and_native_relay_reachable() -> None:
    assert should_dispatch_locally("artifact_manifest")
    assert "artifact_manifest" in _NATIVE_RELAY_BUILTIN_TOOLS


@pytest.mark.asyncio
async def test_artifact_manifest_executes_against_the_runner_workspace(tmp_path) -> None:
    artifact = tmp_path / "result.txt"
    artifact.write_text("exact candidate", encoding="utf-8")

    created = await execute_tool(
        tool_name="artifact_manifest",
        arguments=json.dumps({"mode": "create", "paths": ["result.txt"]}),
        conversation_id="conv-artifact",
        task_id="task-artifact",
        agent_id="agent-artifact",
        runner_workspace=tmp_path,
    )
    manifest = json.loads(created)

    assert manifest["digest"]
    assert len(manifest["files"]) == 1

    verified = await execute_tool(
        tool_name="artifact_manifest",
        arguments=json.dumps({"mode": "verify", "manifest": manifest}),
        conversation_id="conv-artifact",
        task_id="task-artifact",
        agent_id="agent-artifact",
        runner_workspace=tmp_path,
    )

    assert json.loads(verified)["verdict"] == "INTACT"


@pytest.mark.asyncio
async def test_artifact_manifest_prefers_the_bound_child_workspace(tmp_path) -> None:
    parent = tmp_path / "parent"
    child = tmp_path / "child"
    parent.mkdir()
    child.mkdir()
    (child / "child-only.txt").write_text("child candidate", encoding="utf-8")
    conversation_id = "conv-child-artifact"
    bind_session_workspace(conversation_id, str(child))
    try:
        created = await execute_tool(
            tool_name="artifact_manifest",
            arguments=json.dumps({"mode": "create", "paths": ["child-only.txt"]}),
            conversation_id=conversation_id,
            task_id="task-child-artifact",
            agent_id="agent-child-artifact",
            runner_workspace=parent,
        )
    finally:
        clear_session_workspace_binding(conversation_id)

    manifest = json.loads(created)
    assert manifest["roots"] == [
        {"path": str((child / "child-only.txt").resolve()), "kind": "file"}
    ]
    assert list(manifest["files"]) == [str((child / "child-only.txt").resolve())]


def test_artifact_manifest_gate_verifies_in_the_bound_child_workspace(tmp_path) -> None:
    parent = tmp_path / "parent"
    child = tmp_path / "child"
    parent.mkdir()
    child.mkdir()
    artifact = child / "candidate.txt"
    artifact.write_text("exact child candidate", encoding="utf-8")
    manifest = build_manifest([artifact], base=child)
    conversation_id = "conv-child-manifest-gate"
    bind_session_workspace(conversation_id, str(child))
    try:
        error, message = _apply_artifact_manifest_gate(
            {"args": {"artifact_manifest": manifest}},
            "review it",
            parent,
            conversation_id=conversation_id,
        )
    finally:
        clear_session_workspace_binding(conversation_id)

    assert error is None
    assert manifest["digest"][:16] in message
