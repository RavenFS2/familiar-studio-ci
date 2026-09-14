"""Canonical validation for structured local-image tool results."""

from __future__ import annotations

import base64

import pytest

from omnigent.runtime.image_tool_output import (
    build_image_tool_output,
    parse_image_tool_output,
)

_PAYLOADS = {
    "image/png": b"\x89PNG\r\n\x1a\n" + b"\xff" * 32,
    "image/jpeg": b"\xff\xd8\xff" + b"\x00" * 37,
    "image/gif": b"GIF89a" + b"\x00" * 34,
    "image/webp": b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 28,
}


@pytest.mark.parametrize(("mime_type", "raw"), _PAYLOADS.items())
def test_build_image_tool_output_detects_supported_magic(
    mime_type: str,
    raw: bytes,
) -> None:
    encoded = base64.b64encode(raw).decode("ascii")

    result = build_image_tool_output(encoded)

    assert result == {
        "type": "image",
        "data": encoded,
        "mimeType": mime_type,
    }


def test_parse_image_tool_output_canonicalizes_and_builds_data_url() -> None:
    raw = _PAYLOADS["image/png"]
    encoded = base64.b64encode(raw).decode("ascii")
    wrapped = "\n".join([encoded[:20], encoded[20:]])

    parsed = parse_image_tool_output({"type": "image", "data": wrapped, "mimeType": "image/png"})

    assert parsed is not None
    assert parsed.data == encoded
    assert parsed.mcp_content == {
        "type": "image",
        "data": parsed.data,
        "mimeType": "image/png",
    }
    assert parsed.data_url == f"data:image/png;base64,{parsed.data}"


@pytest.mark.parametrize(
    "value",
    [
        None,
        "image",
        {},
        {"type": "text", "text": "not pixels"},
        {"type": "image", "data": "not base64", "mimeType": "image/png"},
        {
            "type": "image",
            "data": base64.b64encode(_PAYLOADS["image/png"]).decode("ascii"),
            "mimeType": "image/jpeg",
        },
        {
            "type": "image",
            "data": base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode("ascii"),
            "mimeType": "image/svg+xml",
        },
    ],
)
def test_parse_image_tool_output_rejects_untrusted_shapes(value: object) -> None:
    assert parse_image_tool_output(value) is None
