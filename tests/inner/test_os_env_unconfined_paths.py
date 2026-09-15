"""Unsandboxed file tools share the reach already granted to their shell."""

from pathlib import Path

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import _handle_helper_request
from omnigent.inner.sandbox import resolve_sandbox


def test_unconfined_agent_can_write_read_and_edit_in_multiple_projects(tmp_path: Path) -> None:
    workspace = tmp_path / "platform"
    workspace.mkdir()
    policy = resolve_sandbox(
        OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none")), workspace
    )
    for directory in ("project/repo", "project/worktrees/worker", "reports"):
        target = tmp_path / directory / "result.txt"
        for request, expected in (
            ({"op": "write", "content": "draft"}, None),
            ({"op": "edit", "oldText": "draft", "newText": "checked"}, None),
            ({"op": "read"}, "checked"),
        ):
            result = _handle_helper_request(
                request={**request, "path": str(target)},
                cwd=workspace,
                shell_path="/bin/sh",
                sandbox=policy,
            )
            assert "error" not in result, result
            if expected is not None:
                assert result["content"] == expected
        assert target.read_text() == "checked"
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("op", ["write", "edit", "read"])
def test_explicit_reach_stays_confined_when_os_sandbox_is_disabled(
    tmp_path: Path, op: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    allowed = tmp_path / "project"
    allowed.mkdir()
    outside = tmp_path / "unassigned.txt"
    outside.write_text("original")
    policy = resolve_sandbox(
        OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(type="none", write_paths=[str(allowed)]),
        ),
        workspace,
    )
    result = _handle_helper_request(
        request={
            "op": op,
            "path": str(outside),
            "content": "changed",
            "oldText": "original",
            "newText": "changed",
        },
        cwd=workspace,
        shell_path="/bin/sh",
        sandbox=policy,
    )
    assert "error" in result
    assert outside.read_text() == "original"
