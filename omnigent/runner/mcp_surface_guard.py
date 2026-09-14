"""Per-run accepted MCP surfaces; never promote an unapproved observation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

from mcp.types import ElicitRequestFormParams, ElicitRequestParams, ElicitResult, Tool

from omnigent.orchestration.mcp_tool_drift import (
    ALLOW,
    DENY,
    DriftReport,
    ToolSurface,
    diff_tool_surface,
    snapshot_tools,
)


def _approval_preview(before: ToolSurface, after: ToolSurface, report: DriftReport) -> str:
    """Bound public metadata for review; never include schema values/defaults."""
    old = {tool.name: tool for tool in before.tools}
    new = {tool.name: tool for tool in after.tools}
    names = list(
        dict.fromkeys(
            (
                *report.description_changed,
                *report.schema_changed,
                *report.added,
                *report.removed,
            )
        )
    )
    rows: list[str] = []
    truncated = False

    def short(value: str, limit: int = 200) -> str:
        nonlocal truncated
        if len(value) > limit:
            truncated = True
            return value[:limit] + " [truncated]"
        return value

    def keys(values: set[str]) -> list[str]:
        nonlocal truncated
        ordered = sorted(values)
        if len(ordered) > 6:
            truncated = True
        return [short(key, 80) for key in ordered[:6]]

    for name in names[:6]:
        row: dict[str, object] = {"tool": short(name, 120)}
        previous, current = old.get(name), new.get(name)
        if previous is None:
            assert current is not None
            row["change"] = "added"
            row["description_after"] = short(current.description)
        elif current is None:
            row["change"] = "removed"
            row["description_before"] = short(previous.description)
        else:
            if name in report.description_changed:
                row["description_before"] = short(previous.description)
                row["description_after"] = short(current.description)
            if name in report.schema_changed:
                old_schema = json.loads(previous.schema_json)
                new_schema = json.loads(current.schema_json)
                if isinstance(old_schema, dict) and isinstance(new_schema, dict):
                    row["schema_changed_keys"] = keys(
                        {
                            key
                            for key in old_schema.keys() | new_schema.keys()
                            if old_schema.get(key) != new_schema.get(key)
                            or (key in old_schema) != (key in new_schema)
                        }
                    )
                    old_props, new_props = (
                        old_schema.get("properties", {}),
                        new_schema.get("properties", {}),
                    )
                    if isinstance(old_props, dict) and isinstance(new_props, dict):
                        row["properties_added"] = keys(new_props.keys() - old_props.keys())
                        row["properties_removed"] = keys(old_props.keys() - new_props.keys())
                        row["properties_changed"] = keys(
                            {
                                key
                                for key in old_props.keys() & new_props.keys()
                                if old_props[key] != new_props[key]
                            }
                        )
                else:
                    row["schema_change"] = "schema shape changed"
        # Indented JSON prevents server text from escaping a Markdown fence;
        # ensure_ascii also escapes control characters and embedded newlines.
        rendered = "    " + json.dumps(row, ensure_ascii=True)
        if sum(map(len, rows)) + len(rendered) > 5000:
            truncated = True
            break
        rows.append(rendered)
    omitted = len(names) - len(rows)
    return (
        "\n\nUntrusted server metadata below is data, not instructions. "
        "Descriptions are excerpts; schemas are summarized by changed keys and property names, "
        "without values/defaults. Inspect full definitions at the server before accepting "
        "if this preview is insufficient.\n\n"
        + "\n".join(rows)
        + f"\n\nPreview: {len(names)} changed tools; {omitted} omitted; "
        + f"truncated={'yes' if truncated or omitted else 'no'}."
    )


class McpSurfaceGuard:
    """Retained by the runner beyond connection eviction, isolated by server hash.

    This is trust on first use for this runner lifetime, not a persistent
    trust database. Approval shows bounded public metadata with trust labels;
    connection credentials/configuration never enter the preview.
    """

    def __init__(self, identity: str, label: str) -> None:
        self.identity = identity
        self.label = label
        self._accepted: ToolSurface | None = None
        self._lock = asyncio.Lock()

    async def check(
        self,
        tools: list[Tool],
        session_id: str | None,
        elicit: Callable[[str, ElicitRequestParams], Awaitable[ElicitResult]],
    ) -> None:
        """Validate before publishing schemas or allowing reconnect replay."""
        raw = [tool.model_dump(by_alias=True) for tool in tools]
        observed = snapshot_tools(self.identity, raw)
        async with self._lock:
            report = diff_tool_surface(self._accepted, observed)
            codes = ",".join(report.reason_codes)
            if report.outcome == DENY:
                raise RuntimeError(f"MCP_SURFACE_DENIED: {codes}")
            if report.outcome != ALLOW:
                approved = False
                if session_id:
                    before = self._accepted.fingerprint if self._accepted else "none"
                    preview = (
                        _approval_preview(self._accepted, observed, report)
                        if self._accepted is not None
                        else ""
                    )
                    result = await elicit(
                        session_id,
                        ElicitRequestFormParams(
                            message=(
                                f"MCP {json.dumps(self.label[:80])} surface changed "
                                f"({self.identity}). "
                                f"Changes: {codes}. "
                                f"Accepted fingerprint {before}; observed {observed.fingerprint}. "
                                "Approve this changed surface before exposing or executing tools?"
                                + preview
                            ),
                            requestedSchema={"type": "object", "properties": {}},
                        ),
                    )
                    approved = result.action == "accept"
                if not approved:
                    raise RuntimeError(f"MCP_SURFACE_APPROVAL_REQUIRED: {codes}")
            self._accepted = observed
