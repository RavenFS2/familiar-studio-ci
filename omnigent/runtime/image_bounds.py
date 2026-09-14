"""Bound an image before it is shown to a vision model.

Dogfood 2026-09-03 P2-6: a Claude worker hung on ``sys_os_view_image`` of a
large screenshot. Provider vision endpoints slow down sharply — and time out —
past roughly 1.5k px on the long edge; the tool used to pass any raster under
5 MB through untouched. This module downscales to a configurable long edge,
re-encodes oversized payloads, and reports the dimensions and a token estimate
so the caller can see the cost of what it is about to send.
"""

from __future__ import annotations

import base64
import io
import math
import os
from dataclasses import dataclass, field

__all__ = [
    "DEFAULT_MAX_EDGE_PX",
    "DEFAULT_MAX_PAYLOAD_BYTES",
    "BoundedImage",
    "bound_image_for_vision",
    "estimate_vision_tokens",
]

#: Long-edge cap (Anthropic's documented sweet spot is ~1568 px).
DEFAULT_MAX_EDGE_PX = 1568
#: Re-encode above this many decoded-payload bytes even when the edge fits.
DEFAULT_MAX_PAYLOAD_BYTES = 2_500_000
#: Provider guidance: about one token per 750 pixels.
_PIXELS_PER_TOKEN = 750.0


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def estimate_vision_tokens(width: int, height: int) -> int:
    """
    :param width: Image width in pixels.
    :param height: Image height in pixels.
    :returns: Approximate prompt tokens the image will cost.
    """
    return max(1, math.ceil((width * height) / _PIXELS_PER_TOKEN))


@dataclass(frozen=True)
class BoundedImage:
    """
    :param data: Base64 payload to send (possibly re-encoded).
    :param meta: ``width`` / ``height`` / ``estimated_tokens`` and, when the
        image was changed, ``downscaled`` plus the ``source_width`` /
        ``source_height`` / ``source_bytes`` it came from.
    :param error: Why the image cannot be bounded to a sendable size, or ``None``.
    """

    data: str
    meta: dict[str, object] = field(default_factory=dict)
    error: str | None = None


def bound_image_for_vision(
    data: str,
    *,
    max_edge_px: int | None = None,
    max_payload_bytes: int | None = None,
) -> BoundedImage:
    """
    Downscale / re-encode *data* so a vision model gets a bounded image.

    :param data: Base64-encoded PNG/JPEG/GIF/WebP bytes.
    :param max_edge_px: Long-edge cap; defaults to ``OMNIGENT_VISION_MAX_EDGE_PX``
        or :data:`DEFAULT_MAX_EDGE_PX`.
    :param max_payload_bytes: Decoded-size cap; defaults to
        ``OMNIGENT_VISION_MAX_BYTES`` or :data:`DEFAULT_MAX_PAYLOAD_BYTES`.
    :returns: A :class:`BoundedImage`. When Pillow is unavailable or the bytes
        do not decode, the original data is returned with empty metadata and
        no error (the caller's signature validation still applies).
    """
    edge_cap = max_edge_px or _int_env("OMNIGENT_VISION_MAX_EDGE_PX", DEFAULT_MAX_EDGE_PX)
    byte_cap = max_payload_bytes or _int_env(
        "OMNIGENT_VISION_MAX_BYTES", DEFAULT_MAX_PAYLOAD_BYTES
    )
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        return BoundedImage(data=data)
    try:
        from PIL import Image
    except Exception:
        return BoundedImage(data=data)
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            source_w, source_h = img.size
            source_format = (img.format or "PNG").upper()
            needs_resize = max(source_w, source_h) > edge_cap
            needs_reencode = len(raw) > byte_cap
            if not needs_resize and not needs_reencode:
                return BoundedImage(
                    data=data,
                    meta={
                        "width": source_w,
                        "height": source_h,
                        "estimated_tokens": estimate_vision_tokens(source_w, source_h),
                    },
                )
            work = img
            if getattr(img, "is_animated", False):
                img.seek(0)
                work = img.copy()
            if needs_resize:
                work = work.copy()
                work.thumbnail((edge_cap, edge_cap))
            width, height = work.size
            has_alpha = work.mode in ("RGBA", "LA", "P") and (
                work.mode != "P" or "transparency" in work.info
            )
            out = io.BytesIO()
            if source_format == "JPEG" or (needs_reencode and not has_alpha):
                work.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
            else:
                if work.mode not in ("RGB", "RGBA", "L", "LA"):
                    work = work.convert("RGBA" if has_alpha else "RGB")
                work.save(out, format="PNG", optimize=True)
            encoded = out.getvalue()
    except Exception:  # not decodable here: leave it to signature validation
        return BoundedImage(data=data)
    if len(encoded) > byte_cap:
        return BoundedImage(
            data=data,
            error=(
                f"image is {len(encoded)} bytes after downscaling to {width}x{height}; "
                f"the vision payload cap is {byte_cap} bytes — crop or compress it first"
            ),
        )
    return BoundedImage(
        data=base64.b64encode(encoded).decode("ascii"),
        meta={
            "width": width,
            "height": height,
            "estimated_tokens": estimate_vision_tokens(width, height),
            "downscaled": True,
            "source_width": source_w,
            "source_height": source_h,
            "source_bytes": len(raw),
        },
    )
