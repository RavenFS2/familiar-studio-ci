"""Vision image bounding (dogfood 2026-09-03 P2-6)."""

from __future__ import annotations

import base64
import io

import pytest

from omnigent.runtime.image_bounds import (
    BoundedImage,
    bound_image_for_vision,
    estimate_vision_tokens,
)


def _png(width: int, height: int) -> str:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode("ascii")


def test_small_image_passes_through_with_dimensions_and_token_estimate() -> None:
    data = _png(640, 480)
    bounded = bound_image_for_vision(data)
    assert bounded.error is None and bounded.data == data
    assert bounded.meta["width"] == 640 and bounded.meta["height"] == 480
    assert bounded.meta["estimated_tokens"] == estimate_vision_tokens(640, 480) == 410
    assert "downscaled" not in bounded.meta


def test_large_image_is_downscaled_to_the_long_edge_cap() -> None:
    data = _png(4000, 3000)
    bounded = bound_image_for_vision(data, max_edge_px=1568)
    assert bounded.error is None
    assert bounded.meta["downscaled"] is True
    assert max(bounded.meta["width"], bounded.meta["height"]) <= 1568
    assert bounded.meta["source_width"] == 4000 and bounded.meta["source_height"] == 3000
    assert len(bounded.data) < len(data)
    # The payload still decodes as a PNG.
    assert base64.b64decode(bounded.data)[:8] == b"\x89PNG\r\n\x1a\n"


def test_undecodable_bytes_are_left_to_signature_validation() -> None:
    bounded = bound_image_for_vision(base64.b64encode(b"not an image at all").decode("ascii"))
    assert isinstance(bounded, BoundedImage)
    assert bounded.meta == {} and bounded.error is None and bounded.data


@pytest.mark.asyncio
async def test_view_image_reports_dimensions_and_shrinks_large_screenshots() -> None:
    from omnigent.tools.builtins.os_env import read_image_from_os_env

    class _Env:
        async def read(self, **kwargs: object) -> dict[str, object]:
            payload = base64.b64decode(_png(3200, 2000))
            return {
                "path": "shot.png",
                "encoding": "base64",
                "content": base64.b64encode(payload).decode("ascii"),
                "total_bytes": len(payload),
                "returned_bytes": len(payload),
                "truncated": False,
            }

    result = await read_image_from_os_env(_Env(), "shot.png")  # type: ignore[arg-type]
    assert result["type"] == "image" and result["mimeType"] == "image/png"
    assert result["downscaled"] is True
    assert max(result["width"], result["height"]) <= 1568
    assert result["estimated_tokens"] > 0
