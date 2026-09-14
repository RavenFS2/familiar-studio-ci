"""Argument parsing helpers for built-in tools."""

from __future__ import annotations

import json
from typing import Any


def parse_bounded_int(
    value: Any,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> tuple[int | None, str | None]:
    """
    Validate an optional integer argument with bounds.

    Rejects booleans explicitly — ``bool`` is an ``int`` subclass, so a
    stray ``true`` from the LLM would otherwise silently coerce to 1.
    Values outside the bounds are clamped, matching the tolerant style
    of ``list_files``-style limits.

    :param value: Raw argument value (``None`` means absent).
    :param name: Argument name for the error message.
    :param default: Value used when absent.
    :param minimum: Inclusive lower clamp bound.
    :param maximum: Inclusive upper clamp bound.
    :returns: ``(value, None)`` on success or ``(None, error)``.
    """
    if value is None:
        return default, None
    if not isinstance(value, int) or isinstance(value, bool):
        return None, f"'{name}' must be an integer"
    return max(minimum, min(value, maximum)), None


def parse_json_object_arguments(
    arguments: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Parse raw tool arguments as a JSON object.

    Empty arguments are treated as ``{}``, so required-argument tools can
    return their normal missing-field errors instead of raising from
    ``json.loads``.
    """
    if not arguments.strip():
        return {}, None
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return None, "malformed JSON arguments"
    if not isinstance(parsed, dict):
        return None, "arguments must be a JSON object"
    return parsed, None
