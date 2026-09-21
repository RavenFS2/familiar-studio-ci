"""Provider boundaries must deliver image pixels as visual content blocks."""

from __future__ import annotations

import base64
from pathlib import Path

from omnigent.claude_native_bridge import _call_mcp_tool, _mcp_response_from_tool_result
from omnigent.inner.claude_sdk_executor import _tool_result_mcp_response
from omnigent.inner.codex_executor import _dynamic_tool_result_payload, _result_log_text
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.openai_agents_sdk_executor import _structured_tool_output
from omnigent.inner.os_env import create_os_environment
from omnigent.inner.pi_executor import _pi_tool_result
from omnigent.tools.builtins.os_env import SysOsReadTool, SysOsViewImageTool

_DATA = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\xff" * 32).decode("ascii")
_IMAGE = {"type": "image", "data": _DATA, "mimeType": "image/png"}


def test_claude_native_mcp_returns_image_block_not_base64_text() -> None:
    response = _mcp_response_from_tool_result(_IMAGE)

    assert response == {"content": [_IMAGE]}
    assert all(block.get("type") != "text" for block in response["content"])


def test_claude_native_local_mcp_call_returns_real_image_block(tmp_path: Path) -> None:
    (tmp_path / "frame.png").write_bytes(base64.b64decode(_DATA))
    env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )
    assert env is not None
    try:
        response = _call_mcp_tool(
            {"name": "sys_os_view_image", "arguments": {"path": "frame.png"}},
            {"sys_os_view_image": SysOsViewImageTool(env)},
            tmp_path / "empty-bridge",
        )
    finally:
        env.close()

    assert response == {"content": [_IMAGE]}


def test_claude_native_local_mcp_keeps_ordinary_result_as_text(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )
    assert env is not None
    try:
        response = _call_mcp_tool(
            {"name": "sys_os_read", "arguments": {"path": "note.txt"}},
            {"sys_os_read": SysOsReadTool(env)},
            tmp_path / "empty-bridge",
        )
    finally:
        env.close()

    assert response["content"][0]["type"] == "text"
    assert "hello" in response["content"][0]["text"]


def test_claude_sdk_mcp_returns_image_block_not_base64_text() -> None:
    response = _tool_result_mcp_response(_IMAGE)

    assert response == {"content": [_IMAGE]}
    assert all(block.get("type") != "text" for block in response["content"])


def test_codex_dynamic_tool_uses_input_image_content_item() -> None:
    response = _dynamic_tool_result_payload(_IMAGE)

    assert response == {
        "success": True,
        "contentItems": [
            {
                "type": "inputImage",
                "imageUrl": f"data:image/png;base64,{_DATA}",
            }
        ],
    }


def test_codex_image_log_text_omits_base64_payload() -> None:
    text = _result_log_text(_IMAGE)

    assert "image/png" in text
    assert _DATA not in text


def test_codex_mime_mismatch_stays_model_text_but_not_log_payload() -> None:
    mismatched = {"type": "image", "data": _DATA, "mimeType": "image/jpeg"}

    logged = _result_log_text(mismatched)
    model_result = _dynamic_tool_result_payload(mismatched)

    assert "image/jpeg" in logged
    assert _DATA not in logged
    assert _DATA in model_result["contentItems"][0]["text"]


def test_openai_agents_uses_structured_tool_output_image() -> None:
    output = _structured_tool_output(_IMAGE)

    assert output == {
        "type": "image",
        "image_url": f"data:image/png;base64,{_DATA}",
        "detail": "auto",
    }


def test_pi_uses_image_content_block_not_json_text() -> None:
    response = _pi_tool_result(_IMAGE)

    assert response == {"content": [_IMAGE], "isError": False}


def test_malformed_image_shape_stays_text_at_every_boundary() -> None:
    malformed = {"type": "image", "data": "not-base64", "mimeType": "image/png"}

    claude_native = _mcp_response_from_tool_result(malformed)
    claude_sdk = _tool_result_mcp_response(malformed)
    codex = _dynamic_tool_result_payload(malformed)
    agents = _structured_tool_output(malformed)
    pi = _pi_tool_result(malformed)

    assert claude_native["content"][0]["type"] == "text"
    assert claude_sdk["content"][0]["type"] == "text"
    assert codex["contentItems"][0]["type"] == "inputText"
    assert agents is malformed
    assert pi["content"][0]["type"] == "text"
