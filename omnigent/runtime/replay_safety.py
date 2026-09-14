"""Replay-safety classification of tools — the prerequisite for turn resume.

The idea is taken from Jixu (joe960913/Jixu, MIT): execution is an immutable
event log, and recovery replays recorded events through a pure reducer WITHOUT
re-calling a live model or tool. What may be re-executed when a turn is
interrupted (no recorded outcome) depends on the tool's side-effect behaviour,
so Jixu classifies effects by their recovery contract. FS has no such
classification yet; this module is that taxonomy applied to FS's own tools.

Three tiers, mapping Jixu's effect contracts onto FS builtins/sys_* tools:

- :data:`ReplaySafety.SAFE` — read-only or idempotent. Re-running an
  interrupted call is a no-op effect-wise (it may cost tokens or re-read state,
  but changes nothing external), so a resumer may re-execute it.
- :data:`ReplaySafety.UNSAFE` — mutates state (local or remote). On replay the
  *recorded* outcome must be re-derived, never re-executed; an interrupted call
  with no recorded outcome must not be blindly re-run.
- :data:`ReplaySafety.NEEDS_RESOLUTION` — an interrupted call's effect is
  genuinely unknowable (arbitrary code, external irreversible sends): a resumer
  cannot tell whether it happened, so an operator must resolve it
  (Jixu's ``occurred`` / ``not_occurred`` / ``abandoned_unknown``).

Conservative by construction: any tool NOT in the registry classifies as
:data:`ReplaySafety.NEEDS_RESOLUTION`. A resumer must never assume a tool is
safe to re-run just because it is unrecognised — that is the whole point of the
taxonomy. This module is pure data + pure functions; it changes no runtime
behaviour and is not yet wired into any resume path.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ReplaySafety(str, Enum):
    """How a tool may be treated when a turn is replayed/resumed."""

    SAFE = "safe"
    UNSAFE = "unsafe"
    NEEDS_RESOLUTION = "needs_resolution"


@dataclass(frozen=True)
class ToolClassification:
    """One tool's replay-safety verdict and why."""

    safety: ReplaySafety
    rationale: str


# The conservative default for any tool not listed below. Never assume an
# unknown tool is re-runnable.
DEFAULT_SAFETY = ReplaySafety.NEEDS_RESOLUTION


def _safe(rationale: str) -> ToolClassification:
    return ToolClassification(ReplaySafety.SAFE, rationale)


def _unsafe(rationale: str) -> ToolClassification:
    return ToolClassification(ReplaySafety.UNSAFE, rationale)


def _resolve(rationale: str) -> ToolClassification:
    return ToolClassification(ReplaySafety.NEEDS_RESOLUTION, rationale)


# Authoritative tool names from omnigent/tools/builtins/__init__.py and the
# sys_* dispatch set in omnigent/runner/tool_dispatch.py. Keep this in sync when
# tools are added — an unlisted tool is treated as NEEDS_RESOLUTION, so a new
# read tool is merely over-cautious until listed, never silently re-executed.
_REGISTRY: dict[str, ToolClassification] = {
    # ── Reads / idempotent → SAFE ────────────────────────────────────────
    "sys_os_read": _safe("reads a file; re-running changes nothing"),
    "list_files": _safe("lists paths; read-only"),
    "search_conversations": _safe("FTS read over sessions"),
    "sys_read_inbox": _safe("reads pending inbox items; read-only"),
    "sys_agent_get": _safe("reads an agent spec"),
    "sys_agent_list": _safe("lists agents; read-only"),
    "sys_list_models": _safe("lists models; read-only"),
    "sys_advise_models": _safe("advisory read; no state change"),
    "advise_models": _safe("advisory read; no state change"),
    "sys_session_get_history": _safe("reads session history"),
    "sys_session_get_info": _safe("reads session metadata"),
    "sys_session_list": _safe("lists sessions; read-only"),
    "sys_scheduled_task_list": _safe("lists scheduled tasks; read-only"),
    "sys_policy_registry": _safe("reads the policy registry"),
    "list_comments": _safe("reads comments; read-only"),
    "load_skill": _safe("loads skill text into context; read-only"),
    "read_skill_file": _safe("reads a skill file; read-only"),
    "github_trending": _safe("read-only GitHub search"),
    "session_diagnostics": _safe("read-only workspace transcript diagnostics"),
    "web_fetch": _safe("read-only fetch; re-running re-reads, no external mutation"),
    "web_search": _safe("read-only search"),
    "web_search_google": _safe("read-only search"),
    "web_search_duckduckgo": _safe("read-only search"),
    "web_search_perplexity": _safe("read-only search"),
    "web_search_tavily": _safe("read-only search"),
    "web_search_nimble": _safe("read-only search"),
    "web_search_keenable": _safe("read-only search"),
    "nimble_research": _safe("read-only research query"),
    "nimble_extract": _safe("read-only extraction"),
    "hindsight_recall": _safe("reads long-term memory; read-only"),
    "browser_snapshot": _safe("reads the current page tree; read-only"),
    "browser_screenshot": _safe("captures the current page; read-only"),
    # ── Known mutations → UNSAFE (replay the recorded outcome, never re-run) ──
    "sys_os_write": _unsafe("writes a file; re-running overwrites"),
    "sys_os_edit": _unsafe("edits a file in place; not idempotent"),
    "memory_manage": _unsafe("writes curated memory"),
    "hindsight_retain": _unsafe("writes long-term memory"),
    "hindsight_reflect": _unsafe("writes reflected memory"),
    "sys_add_policy": _unsafe("mutates the policy set"),
    "sys_scheduled_task_create": _unsafe("creates a scheduled task"),
    "sys_scheduled_task_delete": _unsafe("deletes a scheduled task"),
    "sys_scheduled_task_update": _unsafe("mutates a scheduled task"),
    "sys_session_create": _unsafe("creates a session"),
    "sys_session_close": _unsafe("closes a session"),
    "sys_session_share": _unsafe("changes session sharing"),
    "session_rename": _unsafe("renames a session"),
    "sys_session_rename": _unsafe("renames a session"),
    "sys_timer_set": _unsafe("arms a timer"),
    "sys_timer_cancel": _unsafe("cancels a timer"),
    "sys_terminal_launch": _unsafe("launches a terminal process"),
    "sys_terminal_close": _unsafe("closes a terminal"),
    "sys_emergency_stop": _unsafe("stops a session; control action"),
    "sys_emergency_restart": _unsafe("restarts a session; control action"),
    "emergency_stop": _unsafe("stops a session; control action"),
    "update_comment": _unsafe("mutates a comment"),
    "delivery_receipt": _unsafe("appends a receipt; append-only but not idempotent"),
    "export_agent": _unsafe("writes an export artifact"),
    "session_rename_tool": _unsafe("renames a session"),
    "browser_navigate": _unsafe("navigates the browser; changes page state"),
    "browser_click": _unsafe("clicks in the page; mutates external UI state"),
    "browser_type": _unsafe("types into the page; mutates external UI state"),
    # ── Unknowable interrupted outcome → NEEDS_RESOLUTION ─────────────────
    "sys_os_shell": _resolve("arbitrary command; an interrupted call may or may not have run"),
    "upload_file": _resolve("external upload; partial/unknown outcome on interruption"),
    "download_file": _resolve("external download to disk; unknown outcome on interruption"),
    "sys_agent_download": _resolve("writes a bundle to disk; unknown outcome on interruption"),
    "sys_session_send": _resolve(
        "drives another session; child effect unknowable on interruption"
    ),
    "spawn": _resolve("spawns a sub-agent; child effects unknowable on interruption"),
    "sys_council_send": _resolve("peer message; delivery unknowable on interruption"),
    "sys_council_stage": _resolve("stages a message; delivery unknowable on interruption"),
    "sys_call_async": _resolve("dispatches async work; completion unknowable on interruption"),
    "sys_cancel_async": _resolve("cancels async work; effect unknowable on interruption"),
    "sys_cancel_task": _resolve("cancels a task; effect unknowable on interruption"),
}


def classify(tool_name: str) -> ToolClassification:
    """Return the replay-safety classification for *tool_name*.

    Unknown tools return :data:`DEFAULT_SAFETY` (``NEEDS_RESOLUTION``): a
    resumer must never assume an unrecognised tool is re-runnable.

    :param tool_name: The dispatched tool name, e.g. ``"sys_os_shell"``.
    :returns: The :class:`ToolClassification`.
    """
    return _REGISTRY.get(
        tool_name,
        ToolClassification(DEFAULT_SAFETY, "unlisted tool; conservative default"),
    )


def is_replay_safe(tool_name: str) -> bool:
    """Whether an interrupted call to *tool_name* may be safely re-executed."""
    return classify(tool_name).safety is ReplaySafety.SAFE


def requires_resolution(tool_name: str) -> bool:
    """Whether an interrupted call to *tool_name* needs operator resolution."""
    return classify(tool_name).safety is ReplaySafety.NEEDS_RESOLUTION


def classified_tools() -> dict[str, ToolClassification]:
    """A copy of the full classification registry (for audit/inspection)."""
    return dict(_REGISTRY)
