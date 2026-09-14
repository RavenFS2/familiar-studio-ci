"""Native-relay advertisement and execution for local image observation."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool

_PNG = b"\x89PNG\r\n\x1a\n" + b"\xff" * 32


def test_native_relay_advertises_image_viewer_with_real_schema() -> None:
    schemas = {schema["name"]: schema for schema in build_native_relay_tool_schemas(None)}

    image = schemas["sys_os_view_image"]
    assert image["parameters"]["required"] == ["path"]
    assert image["parameters"]["additionalProperties"] is False


@pytest.mark.asyncio
async def test_execute_tool_returns_image_content_for_runner_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "frame.png").write_bytes(_PNG)

    output = await execute_tool(
        tool_name="sys_os_view_image",
        arguments='{"path":"frame.png"}',
        conversation_id="conv_image",
        runner_workspace=tmp_path,
    )

    assert json.loads(output) == {
        "type": "image",
        "data": base64.b64encode(_PNG).decode("ascii"),
        "mimeType": "image/png",
    }


@pytest.mark.asyncio
async def test_execute_tool_does_not_fall_through_dispatch_table(tmp_path: Path) -> None:
    (tmp_path / "frame.png").write_bytes(_PNG)

    output = await execute_tool(
        tool_name="sys_os_view_image",
        arguments='{"path":"frame.png"}',
        conversation_id="conv_image",
        runner_workspace=tmp_path,
    )

    assert "not implemented" not in output
    assert "not in local dispatch table" not in output
