"""Workspace and payload safety contracts for ``sys_os_view_image``."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import OSEnvironment, create_os_environment
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.os_env import (
    MAX_INLINE_IMAGE_BYTES,
    MAX_SOURCE_IMAGE_BYTES,
    SysOsViewImageTool,
    build_os_env_tools,
    read_image_from_os_env,
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"\xff" * 32
_CTX = ToolContext(task_id="task", agent_id="agent", workspace=Path("."))


def _tool(
    root: Path,
    *,
    read_paths: list[str] | None = None,
) -> tuple[SysOsViewImageTool, OSEnvironment]:
    env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(root),
            sandbox=OSEnvSandboxSpec(type="none", read_paths=read_paths or [str(root)]),
            fork=False,
        )
    )
    assert env is not None
    return SysOsViewImageTool(env), env


def test_builder_advertises_workspace_image_viewer(tmp_path: Path) -> None:
    _image_tool, env = _tool(tmp_path)
    try:
        tools = {entry.name(): entry for entry in build_os_env_tools(env)}
    finally:
        env.close()

    schema = tools["sys_os_view_image"].get_schema()["function"]
    assert schema["parameters"]["required"] == ["path"]
    assert schema["parameters"]["additionalProperties"] is False


def test_view_image_returns_canonical_visual_block(tmp_path: Path) -> None:
    (tmp_path / "frame.png").write_bytes(_PNG)
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"frame.png"}', _CTX))
    finally:
        env.close()

    assert result == {
        "type": "image",
        "data": base64.b64encode(_PNG).decode("ascii"),
        "mimeType": "image/png",
    }


def test_view_image_rejects_text_disguised_as_png(tmp_path: Path) -> None:
    (tmp_path / "fake.png").write_text("not an image", encoding="utf-8")
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"fake.png"}', _CTX))
    finally:
        env.close()

    assert result["error"] == "unsupported_image_type"
    assert "data" not in result


def test_view_image_rejects_oversized_payload_without_partial_base64(
    tmp_path: Path,
) -> None:
    oversized = tmp_path / "oversized.png"
    with oversized.open("wb") as stream:
        stream.write(b"\x89PNG\r\n\x1a\n\xff")
        stream.truncate(MAX_INLINE_IMAGE_BYTES + 1)
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"oversized.png"}', _CTX))
    finally:
        env.close()

    assert result["error"] == "image_too_large"
    assert result["max_bytes"] == MAX_INLINE_IMAGE_BYTES
    assert "data" not in result
    assert "content" not in result


def test_view_image_caps_large_utf8_disguise_before_text_decoding(tmp_path: Path) -> None:
    oversized = tmp_path / "oversized-ascii.png"
    oversized.write_bytes(b"A" * (MAX_INLINE_IMAGE_BYTES + 1))
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"oversized-ascii.png"}', _CTX))
    finally:
        env.close()

    assert result["error"] == "image_too_large"
    assert "data" not in result
    assert "content" not in result


@pytest.mark.asyncio
async def test_view_image_rejects_returned_bytes_over_cap_after_stale_stat() -> None:
    class _GrowingEnvironment:
        async def read(self, **kwargs: object) -> dict[str, object]:
            return {
                "encoding": "base64",
                "content": base64.b64encode(_PNG).decode("ascii"),
                "total_bytes": MAX_SOURCE_IMAGE_BYTES,
                "returned_bytes": MAX_SOURCE_IMAGE_BYTES + 1,
                "truncated": False,
            }

    result = await read_image_from_os_env(  # type: ignore[arg-type]
        _GrowingEnvironment(),
        "growing.png",
    )

    assert result["error"] == "image_too_large"
    assert "data" not in result


def test_view_image_rejects_relative_traversal(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-image.png"
    outside.write_bytes(_PNG)
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"../outside-image.png"}', _CTX))
    finally:
        env.close()

    assert "error" in result
    assert "data" not in result


def test_view_image_rejects_ungranted_absolute_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(_PNG)
    tool, env = _tool(workspace)
    try:
        result = json.loads(tool.invoke(json.dumps({"path": str(outside)}), _CTX))
    finally:
        env.close()

    assert "error" in result
    assert "data" not in result


def test_view_image_accepts_absolute_path_with_read_grant(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    granted = tmp_path / "granted"
    granted.mkdir()
    image = granted / "frame.png"
    image.write_bytes(_PNG)
    tool, env = _tool(workspace, read_paths=[str(granted)])
    try:
        result = json.loads(tool.invoke(json.dumps({"path": str(image)}), _CTX))
    finally:
        env.close()

    assert result == {
        "type": "image",
        "data": base64.b64encode(_PNG).decode("ascii"),
        "mimeType": "image/png",
    }


def test_view_image_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-symlink-image.png"
    outside.write_bytes(_PNG)
    link = tmp_path / "escaped.png"
    link.symlink_to(outside)
    tool, env = _tool(tmp_path)
    try:
        result = json.loads(tool.invoke('{"path":"escaped.png"}', _CTX))
    finally:
        env.close()

    assert "error" in result
    assert "data" not in result
