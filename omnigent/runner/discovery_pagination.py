"""Bounded discovery pages and continuation cursors for runner list tools.

The dispatcher owns server reads; this module owns their wire representation,
size limits and continuation validation, including failed source reads.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import cast

from omnigent.json_types import JsonObject as _JsonObject


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


_DISCOVERY_LIST_MAX_LIMIT = 100
# Match the existing default ceiling for ``sys_os_shell`` output. Discovery
# tools stay below the same Omnigent-owned budget instead of guessing a
# harness-specific limit.
_DISCOVERY_LIST_OUTPUT_MAX_CHARS = 100_000
_DISCOVERY_CURSOR_MAX_CHARS = 40_000
_DISCOVERY_START = "start"
_DISCOVERY_AT = "at"
_DISCOVERY_END = "end"
_DiscoveryState = tuple[str, str | None]


def _discovery_list_window(
    args: _JsonObject,
    tool_name: str,
    page_sections: tuple[str, ...],
    filters: _JsonObject,
) -> tuple[int | None, dict[str, _DiscoveryState], bool] | str:
    """Validate discovery pagination and decode its opaque continuation cursor."""
    limit = args.get("limit")
    if "limit" in args and (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= _DISCOVERY_LIST_MAX_LIMIT
    ):
        return json.dumps(
            {
                "error": (
                    f"{tool_name}: 'limit' must be an integer between 1 and "
                    f"{_DISCOVERY_LIST_MAX_LIMIT}"
                )
            }
        )
    cursor = args.get("cursor")
    state: dict[str, _DiscoveryState] = dict.fromkeys(page_sections, (_DISCOVERY_START, None))
    if cursor is None:
        return cast(int | None, limit), state, False
    if not isinstance(cursor, str) or not cursor:
        return json.dumps({"error": f"{tool_name}: 'cursor' must be a non-empty string"})
    if len(cursor) > _DISCOVERY_CURSOR_MAX_CHARS:
        return json.dumps({"error": f"{tool_name}: pagination cursor is too long"})
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if not isinstance(payload, dict) or set(payload) != {"v", "tool", "filters", "sections"}:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("v") != 1:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("tool") != tool_name:
        return json.dumps({"error": f"{tool_name}: cursor was minted by a different tool"})
    if payload.get("filters") != filters:
        return json.dumps({"error": f"{tool_name}: cursor uses different filter arguments"})
    sections = payload.get("sections")
    if not isinstance(sections, dict) or set(sections) != set(page_sections):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    for name in state:
        value = sections.get(name)
        if not isinstance(value, list) or len(value) != 2:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        tag, position = value
        if tag in {_DISCOVERY_START, _DISCOVERY_END}:
            if position is not None:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        elif tag == _DISCOVERY_AT:
            if not isinstance(position, str) or not position:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        else:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        state[name] = (tag, cast(str | None, position))
    return cast(int | None, limit), state, True


def _encode_discovery_cursor(
    tool_name: str,
    filters: _JsonObject,
    state: dict[str, _DiscoveryState],
) -> str | None:
    """Serialize a discovery continuation cursor without exposing its shape."""
    payload = json.dumps(
        {
            "v": 1,
            "tool": tool_name,
            "filters": filters,
            "sections": {name: list(value) for name, value in state.items()},
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    cursor = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return cursor if len(cursor) <= _DISCOVERY_CURSOR_MAX_CHARS else None


@dataclass(frozen=True)
class _DiscoveryPage:
    """Rows and continuation state from one discovery source."""

    rows: list[_JsonObject]
    has_more: bool
    next_after: str | None = None
    failed: bool = False


def _parse_discovery_page(body: object) -> _DiscoveryPage:
    """Validate the server envelope before trusting its continuation state."""
    if not isinstance(body, dict):
        return _DiscoveryPage([], False, failed=True)
    data = body.get("data")
    if not isinstance(data, list):
        return _DiscoveryPage([], False, failed=True)
    rows: list[_JsonObject] = []
    for row in data:
        if not isinstance(row, dict):
            return _DiscoveryPage([], False, failed=True)
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            return _DiscoveryPage([], False, failed=True)
        rows.append(row)
    has_more = body.get("has_more", False)
    last_id = body.get("last_id")
    if not isinstance(has_more, bool):
        return _DiscoveryPage([], False, failed=True)
    if last_id is not None and (not isinstance(last_id, str) or not last_id):
        return _DiscoveryPage([], False, failed=True)
    if has_more and last_id is None:
        return _DiscoveryPage([], False, failed=True)
    return _DiscoveryPage(rows, has_more, cast(str | None, last_id))


def _bounded_discovery_result(
    sections: dict[str, list[_JsonObject]],
    *,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    source_pages: dict[str, _DiscoveryPage],
    page_sections: tuple[str, ...] | None = None,
    tool_name: str,
    filters: _JsonObject,
) -> str:
    """Keep a small legacy result intact, otherwise return a fitting page."""
    complete = json.dumps(sections)
    if (
        limit is None
        and not continued
        and not any(page.failed for page in source_pages.values())
        and not any(page.has_more for page in source_pages.values())
        and len(complete) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS
    ):
        return complete

    requested_limit = limit or _DISCOVERY_LIST_MAX_LIMIT
    paged = page_sections or tuple(sections)

    def _candidate(candidate_limit: int) -> str | None:
        page = dict(sections)
        has_more: dict[str, bool] = {}
        next_state = dict(cursor_state)
        for name in paged:
            rows = sections[name]
            page_rows = rows[:candidate_limit]
            page[name] = page_rows
            source_page = source_pages[name]
            if source_page.failed:
                # A failed read proves neither progress nor exhaustion. Keep
                # the incoming position so the continuation retries it.
                has_more[name] = True
                continue
            has_more[name] = len(rows) > candidate_limit or source_page.has_more
            if not has_more[name]:
                next_state[name] = (_DISCOVERY_END, None)
            elif page_rows:
                if name == "local_configs":
                    position = _optional_string(page_rows[-1].get("path"))
                else:
                    identifier = "agent_id" if name == "builtins" else "session_id"
                    position = _optional_string(page_rows[-1].get(identifier))
                if position is not None:
                    next_state[name] = (_DISCOVERY_AT, position)
            elif source_page.has_more and source_page.next_after is not None:
                next_state[name] = (_DISCOVERY_AT, source_page.next_after)
        metadata: dict[str, object] = {
            "limit": candidate_limit,
            "has_more": has_more,
        }
        if any(has_more.values()):
            cursor = _encode_discovery_cursor(tool_name, filters, next_state)
            if cursor is None:
                return None
            metadata["next_cursor"] = cursor
        return json.dumps({**page, "page": metadata})

    # Cursor size depends on the last returned row, so serialized page size is
    # not monotonic in the row limit. Check the bounded public range directly.
    for candidate_limit in range(requested_limit, 0, -1):
        candidate = _candidate(candidate_limit)
        if candidate is not None and len(candidate) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
            return candidate

    empty_page = _candidate(0)
    if empty_page is None:
        return json.dumps(
            {
                "error": (
                    f"Discovery continuation exceeds the {_DISCOVERY_CURSOR_MAX_CHARS}-character "
                    "cursor limit."
                )
            }
        )
    if len(empty_page) > _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
        kind = "fixed_section"
        oversized_sections = [
            name for name, rows in sections.items() if name not in paged and rows
        ]
    else:
        kind = "paginated_row"
        oversized_sections = [name for name in paged if sections[name]]
    return json.dumps(
        {
            "error": (
                f"Discovery result exceeds the {_DISCOVERY_LIST_OUTPUT_MAX_CHARS}-character "
                "output limit even at the smallest page."
            ),
            "page": {"has_more": {name: source_pages[name].has_more for name in paged}},
            "oversized": {"kind": kind, "sections": oversized_sections},
        }
    )
