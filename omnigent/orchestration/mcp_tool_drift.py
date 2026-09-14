"""MCP tool-surface snapshots and drift detection.

The policy engine judges a tool CALL. It cannot see the thing that makes
an MCP server dangerous over time: the server silently rewriting a
tool's description or schema between runs, so the text the model obeys
today is not the text a human approved yesterday. That is the rug-pull /
tool-poisoning vector, and it is invisible to every ALLOW/ASK/DENY rule
we have.

This kernel makes the surface itself comparable: snapshot a server's
advertised tools, fingerprint them, and diff two snapshots into typed
drift codes with a verdict an operator or policy can act on. The
schema-drift framing is adapted from KryptosAI/mcp-observatory (MIT,
snapshot tool schemas and fail when a server's surface changes) and
snyk/agent-scan (Apache-2.0, tool-poisoning and rug-pull detection).

Pure and total: no I/O, no network, no clock. Fetching ``tools/list`` is
the caller's job; persisting a baseline is the caller's job; this module
only judges the two payloads it is handed. Fail-closed: an unreadable
surface (malformed entries, duplicate tool names, a snapshot from a
different server) is :data:`DENY`, never a quiet ALLOW.

Normalization is deliberate so honest churn does not cry wolf:
descriptions compare with whitespace collapsed, schemas compare as
canonical (key-sorted) JSON. A reformat is not drift; a word change is.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

# ── Outcomes ─────────────────────────────────────────────────────

ALLOW = "ALLOW"
ASK = "ASK"
DENY = "DENY"

# ── Reason codes ─────────────────────────────────────────────────

SERVER_MISMATCH = "SERVER_MISMATCH"
MALFORMED_SURFACE = "MALFORMED_SURFACE"
TOOL_ADDED = "TOOL_ADDED"
TOOL_REMOVED = "TOOL_REMOVED"
DESCRIPTION_CHANGED = "DESCRIPTION_CHANGED"
SCHEMA_CHANGED = "SCHEMA_CHANGED"

_REASON_CODE_ORDER: tuple[str, ...] = (
    SERVER_MISMATCH,
    MALFORMED_SURFACE,
    TOOL_ADDED,
    TOOL_REMOVED,
    DESCRIPTION_CHANGED,
    SCHEMA_CHANGED,
)

_WHITESPACE_RE = re.compile(r"\s+")

# MCP spells the input schema ``inputSchema``; accept the snake_case
# spelling too since several servers and SDK wrappers emit it.
_SCHEMA_KEYS = ("inputSchema", "input_schema", "schema")


def _normalize_text(value: object) -> str:
    """Collapse whitespace so reformatting is not mistaken for drift."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", value).strip()


def _canonical_json(value: object) -> str:
    """Key-sorted, compact JSON so key order is not drift."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class ToolSnapshot:
    """
    One advertised tool, normalized for comparison.

    :param name: The tool name as advertised.
    :param description: The description with whitespace collapsed —
        this is the text the model actually reads and obeys.
    :param schema_json: The input schema as canonical JSON.
    """

    name: str
    description: str
    schema_json: str


@dataclass(frozen=True, slots=True)
class ToolSurface:
    """
    A server's advertised tool surface at one point in time.

    :param server: The MCP server identifier the snapshot belongs to.
    :param tools: Snapshots sorted by name (so payload order is not
        drift).
    :param malformed: Entries that could not be read as a tool
        (non-dict, missing/blank name, or a duplicate name shadowing an
        earlier entry). Non-zero makes any diff fail closed.
    """

    server: str
    tools: tuple[ToolSnapshot, ...]
    malformed: int

    @property
    def fingerprint(self) -> str:
        """
        :returns: Short stable digest of ``server`` + the normalized
            tools — suitable for pinning a baseline in evidence. The
            ``malformed`` count is deliberately excluded: it describes
            a read failure, not the surface's content.
        """
        payload = _canonical_json(
            {
                "server": self.server,
                "tools": [
                    {"name": t.name, "description": t.description, "schema": t.schema_json}
                    for t in self.tools
                ],
            }
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class DriftReport:
    """
    Result of comparing two surfaces.

    :param outcome: :data:`ALLOW` (no drift), :data:`ASK` (drift a
        human should confirm), :data:`DENY` (surface unreadable or from
        the wrong server).
    :param reason_codes: Drift codes in canonical order.
    :param added: Tool names present only in the new surface.
    :param removed: Tool names present only in the old surface.
    :param description_changed: Tools whose description text changed.
    :param schema_changed: Tools whose input schema changed.
    :param baseline_established: The comparison had no prior surface,
        so this snapshot becomes the baseline (first sight is not
        drift).
    """

    outcome: str
    reason_codes: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    description_changed: tuple[str, ...] = ()
    schema_changed: tuple[str, ...] = ()
    baseline_established: bool = False

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this report."""
        return {
            "outcome": self.outcome,
            "reason_codes": list(self.reason_codes),
            "added": list(self.added),
            "removed": list(self.removed),
            "description_changed": list(self.description_changed),
            "schema_changed": list(self.schema_changed),
            "baseline_established": self.baseline_established,
        }


def snapshot_tools(server: str, tools: list[Any]) -> ToolSurface:
    """
    Build a normalized surface from a raw ``tools/list`` payload.

    Defensive by construction: an entry that is not a dict, carries no
    usable ``name``, or repeats a name already seen (shadowing — itself
    a poisoning shape) is counted in ``malformed`` and dropped rather
    than raising.

    :param server: The server identifier this payload came from.
    :param tools: The raw ``tools`` array.
    :returns: The :class:`ToolSurface`.
    """
    seen: dict[str, ToolSnapshot] = {}
    malformed = 0
    for entry in tools or []:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name or name in seen:
            malformed += 1
            continue
        schema: object = {}
        for key in _SCHEMA_KEYS:
            if key in entry:
                schema = entry.get(key)
                break
        seen[name] = ToolSnapshot(
            name=name,
            description=_normalize_text(entry.get("description")),
            schema_json=_canonical_json(schema),
        )
    ordered = tuple(seen[name] for name in sorted(seen))
    return ToolSurface(server=server, tools=ordered, malformed=malformed)


def diff_tool_surface(before: ToolSurface | None, after: ToolSurface) -> DriftReport:
    """
    Compare a baseline surface with a freshly observed one.

    :param before: The stored baseline, or ``None`` on first sight.
    :param after: The newly observed surface.
    :returns: The :class:`DriftReport`. No drift is :data:`ALLOW`; any
        drift is :data:`ASK` (this kernel never auto-denies a legitimate
        change — a human or a policy decides); an unreadable or
        mismatched surface is :data:`DENY`.
    """
    if before is not None and before.server != after.server:
        return DriftReport(outcome=DENY, reason_codes=(SERVER_MISMATCH,))
    if after.malformed or (before is not None and before.malformed):
        return DriftReport(outcome=DENY, reason_codes=(MALFORMED_SURFACE,))
    if before is None:
        return DriftReport(outcome=ALLOW, baseline_established=True)

    old = {tool.name: tool for tool in before.tools}
    new = {tool.name: tool for tool in after.tools}
    shared = old.keys() & new.keys()

    added = tuple(sorted(new.keys() - old.keys()))
    removed = tuple(sorted(old.keys() - new.keys()))
    description_changed = tuple(
        sorted(name for name in shared if old[name].description != new[name].description)
    )
    schema_changed = tuple(
        sorted(name for name in shared if old[name].schema_json != new[name].schema_json)
    )

    found = set()
    if added:
        found.add(TOOL_ADDED)
    if removed:
        found.add(TOOL_REMOVED)
    if description_changed:
        found.add(DESCRIPTION_CHANGED)
    if schema_changed:
        found.add(SCHEMA_CHANGED)
    codes = tuple(code for code in _REASON_CODE_ORDER if code in found)

    return DriftReport(
        outcome=ASK if codes else ALLOW,
        reason_codes=codes,
        added=added,
        removed=removed,
        description_changed=description_changed,
        schema_changed=schema_changed,
    )
