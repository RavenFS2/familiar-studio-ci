"""Validate and adapt canonical inline-image tool results.

The runner, MCP relays, and provider SDKs share one JSON shape for an image:
``{"type":"image","data":"<base64>","mimeType":"image/png"}``.  Treating
an arbitrary image-looking mapping as pixels is unsafe and can also turn a
large base64 string into prompt text, so every provider boundary uses the
same signature-aware parser from this module.
"""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.json_types import JsonObject
from omnigent.runtime.tool_result_replay import canonical_image_payload

_SUPPORTED_MEDIA_TYPES = (
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
)


@dataclass(frozen=True)
class InlineImageToolOutput:
    """One validated, canonical inline raster image."""

    data: str
    media_type: str

    @property
    def mcp_content(self) -> JsonObject:
        """Return the MCP ``ImageContent`` JSON shape."""
        return {
            "type": "image",
            "data": self.data,
            "mimeType": self.media_type,
        }

    @property
    def data_url(self) -> str:
        """Return an inline data URL for Codex/OpenAI structured outputs."""
        return f"data:{self.media_type};base64,{self.data}"


def parse_image_tool_output(value: object) -> InlineImageToolOutput | None:
    """Validate a canonical image-result mapping.

    Validation includes strict/canonical base64 and a declared MIME-to-magic
    match. Unsupported types (including SVG) and mismatched signatures return
    ``None`` so callers retain their ordinary text-result behavior.
    """
    if not isinstance(value, dict) or value.get("type") != "image":
        return None
    data = value.get("data")
    media_type = value.get("mimeType")
    if not isinstance(data, str) or not isinstance(media_type, str):
        return None
    canonical = canonical_image_payload(data, media_type)
    if canonical is None:
        return None
    return InlineImageToolOutput(data=canonical, media_type=media_type)


def build_image_tool_output(data: str) -> JsonObject | None:
    """Detect a supported raster's MIME from its base64 payload.

    The first supported type whose magic bytes match wins. The returned data
    is canonicalized by the same validator provider adapters use.
    """
    for media_type in _SUPPORTED_MEDIA_TYPES:
        canonical = canonical_image_payload(data, media_type)
        if canonical is not None:
            return InlineImageToolOutput(canonical, media_type).mcp_content
    return None
