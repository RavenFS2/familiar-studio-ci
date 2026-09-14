"""Built-in safety policies for common guardrails.

Provides ready-to-use policy callables that admins and users
can attach to sessions via the CRUD API without writing custom
Python. Each callable follows the :class:`PolicyEvent` →
:class:`PolicyResponse` contract.
"""

from __future__ import annotations

import hashlib as _hashlib
import json as _json
import re as _re
from typing import Literal

from omnigent.policies.schema import (
    PolicyCallable,
    PolicyEvent,
    PolicyResponse,
    StateUpdateEntry,
    request_attachments,
    request_user_text,
)

_ALLOW: PolicyResponse = {"result": "ALLOW"}

_SYS_OS_TOOLS = frozenset(
    {
        "sys_os_read",
        "sys_os_view_image",
        "sys_os_write",
        "sys_os_edit",
        "sys_os_shell",
        "sys_os_process_start",
        "sys_os_process_status",
        "sys_os_process_logs",
        "sys_os_process_stop",
    }
)

# Claude Code / Codex native tools that MUTATE a file, surfaced via the
# PreToolUse hook contract. Single source of truth: the write policies in
# ``omnigent.policies.builtins.orchestration`` build their gated sets from
# this, and it must stay equal to ``_CLAUDE_NATIVE_EDIT_TOOLS`` in
# ``omnigent.server.routes._sessions.common`` (asserted in the tests).
NATIVE_WRITE_TOOLS: frozenset[str] = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

# Every tool name that mutates a file, across every harness dialect the
# platform bridges: the Omnigent builtins, the Claude/Codex native tools, Pi's
# lowercase aliases, the ACP ``fs/write_text_file`` delegation, and the Goose /
# Hermes developer extension. ONE set, consumed by every write-gating policy
# (``read_only_os``, ``worktree_guard``, ``path_confined_writes``): a policy
# that built its own copy fell out of sync and let ``write_text_file`` through
# a report-only agent.
WRITE_TOOLS: frozenset[str] = NATIVE_WRITE_TOOLS | frozenset(
    {
        "sys_os_write",
        "sys_os_edit",
        "write",
        "edit",
        "write_file",
        "write_text_file",
        "developer__write",
        "developer__edit",
        "developer__text_editor",
    }
)

# Claude Code and Codex native tool names surfaced via the PreToolUse /
# PostToolUse hook contract (see ``omnigent.native_policy_hook``).
# These bypass Omnigent' ``sys_os_*`` MCP tools and execute directly
# inside the CLI subprocess.
_NATIVE_OS_TOOLS = NATIVE_WRITE_TOOLS | {"Bash", "Read", "Glob", "Grep"}

# Cursor SDK native tool names surfaced via the preToolUse hook
# (see ``omnigent.inner.cursor_policy_hook``). Cursor uses ``Shell``
# for its terminal tool (not ``Bash``). ``Read`` / ``Write`` / ``Edit``
# are already in ``_NATIVE_OS_TOOLS`` above.
_CURSOR_NATIVE_OS_TOOLS = frozenset({"Shell"})

# Pi native tool names (lowercase), surfaced via the pi ``tool_call``
# extension hook (see ``omnigent.inner.pi_executor._gate_native_tool``).
# Pi runs these in-process and routes them through the same TOOL_CALL
# policy verdict — but under its own names, distinct from the
# Claude/Codex-cased ``_NATIVE_OS_TOOLS``. Pi uses the same argument keys
# as the Omnigent ``sys_os_*`` tools (``path`` / ``command``), so the
# previews below resolve without a Pi-specific arg branch.
_PI_NATIVE_OS_TOOLS = frozenset({"read", "bash", "write", "edit"})

# Hermes Agent tool names surfaced via the ``pre_tool_call`` shell hook
# (see ``omnigent.inner.hermes_policy_hook``). Hermes uses its own naming
# convention for file/shell operations.
_HERMES_OS_TOOLS = frozenset(
    {"terminal", "execute_code", "read_file", "write_file", "search_files"}
)

# Goose native tool names. Goose namespaces its built-in "developer" extension
# tools as ``developer__<tool>``; ``shell`` is the terminal tool and
# ``write`` / ``edit`` / ``text_editor`` / ``read_image`` / ``tree`` are the file
# tools (names vary slightly by Goose version, so cover both the split write/edit
# and the unified text_editor spellings).
_GOOSE_NATIVE_OS_TOOLS = frozenset(
    {
        "developer__shell",
        "developer__write",
        "developer__edit",
        "developer__text_editor",
        "developer__read_image",
        "developer__tree",
    }
)

# opencode-native permission CATEGORIES (the ``permission`` field of a
# ``permission.asked`` event, mapped to the policy-event tool name by the SSE
# forwarder — live-verified against 1.17.7). opencode collapses write/edit/patch
# into ``edit``; ``bash`` is its shell tool (``ShellID.ToolID``). ``bash`` /
# ``read`` / ``edit`` overlap the lowercase pi set above, but list them
# explicitly so opencode coverage does not silently depend on that set, and add
# the file-search categories (``grep`` / ``glob``) pi lacks.
_OPENCODE_NATIVE_OS_TOOLS = frozenset({"bash", "edit", "read", "grep", "glob"})

# Codex in-process harness tool names surfaced as observational
# ``ToolCallRequest`` events. The codex app-server executor translates
# ``commandExecution`` items to a ``ToolCallRequest(name="shell")`` and
# ``fileChange`` items to ``ToolCallRequest(name="apply_patch")``. Only
# the shell tool needs to be in the OS gate here; apply_patch carries no
# ``command`` argument, so the shell-preview branch below is not reached.
_CODEX_IN_PROCESS_OS_TOOLS = frozenset({"shell"})


# ── Rate limiting ────────────────────────────────────────────────────────────


def max_tool_calls_per_session(limit: int = 100) -> PolicyCallable:
    """Factory: deny after *limit* total tool calls in the session.

    Uses ``event["session_state"]`` to persist the counter across
    turns. Returns ``state_updates`` to increment the count on
    each tool call.

    :param limit: Maximum tool calls allowed across the entire
        session. Defaults to ``100``.
    :returns: A policy callable that DENYs after the limit.
    """

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate the session-wide rate limit.

        :param event: Policy event dict.
        :returns: DENY if over limit, ALLOW otherwise.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        state = event.get("session_state") or {}
        count_value = state.get("_policy_tool_call_count", 0)
        count = int(count_value) if isinstance(count_value, int | float | str) else 0
        if count >= limit:
            return {
                "result": "DENY",
                "reason": f"Exceeded {limit} tool calls this session",
            }
        return {
            "result": "ALLOW",
            "state_updates": [
                {"key": "_policy_tool_call_count", "action": "increment", "value": 1},
            ],
        }

    return evaluate


_LOOP_STATE_KEY = "_policy_loop_recent_hashes"
_DEAD_ROUTE_STREAK_KEY = "_policy_loop_dead_route_streak"
_DEAD_ROUTE_BLOCKED_KEY = "_policy_loop_dead_routes"

# Heuristic prefixes for failed tool output. Kept local so this policy
# does not depend on ``context.detect_thrashing``.
_FAILURE_PREFIXES: tuple[str, ...] = (
    "error:",
    "error -",
    "failed:",
    "traceback (most recent call last)",
    "exception:",
    "fatal:",
    "command failed",
    "permission denied",
    "no such file or directory",
    "enoent:",
    "eacces:",
    "eperm:",
)

# `\S` (not `.`) after the lookahead: `\s*` must not be able to
# backtrack onto the space before `null`/`false` and still match.
_ERROR_JSON_RE = _re.compile(
    r'^\s*\{[^}]*"error"\s*:\s*(?!null\b|false\b)\S',
    _re.DOTALL,
)
_IS_ERROR_FLAG_RE = _re.compile(
    r'"(?:is_error|iserror)"\s*:\s*true',
    _re.IGNORECASE,
)

_DEAD_ROUTE_DIAGNOSTIC = (
    "The current approach is failing. Do not retry this identical tool call. "
    "Try a materially different approach (different tool, different arguments, "
    "or ask for help) before repeating this exact failing call."
)


def _args_hash(tool_name: str, arguments: object) -> str:
    """Deterministic hash of (tool_name, arguments).

    :param tool_name: Tool being called.
    :param arguments: Arguments dict (or any JSON-serializable value).
    :returns: SHA-256 hex digest identifying this (tool, args) pair.
    """
    blob = _json.dumps({"t": tool_name, "a": arguments}, sort_keys=True, default=str)
    return _hashlib.sha256(blob.encode()).hexdigest()


def _failure_signature(result: str) -> str:
    """Stable hash of a normalized failed tool result.

    Whitespace is collapsed and case folded so two copies of the same
    error still match when formatting differs trivially.

    :param result: Raw tool-result text.
    :returns: SHA-256 hex digest of the normalized failure text.
    """
    normalized = " ".join(result.strip().lower().split())
    return _hashlib.sha256(normalized.encode()).hexdigest()


def _dead_route_hash(tool_name: str, arguments: object, failure_sig: str) -> str:
    """Hash of ``(tool_name, arguments, failure-signature)``.

    :param tool_name: Tool that failed.
    :param arguments: Arguments of the failing call.
    :param failure_sig: Normalized failure signature hash.
    :returns: SHA-256 hex digest identifying this dead route.
    """
    blob = _json.dumps(
        {"t": tool_name, "a": arguments, "f": failure_sig},
        sort_keys=True,
        default=str,
    )
    return _hashlib.sha256(blob.encode()).hexdigest()


def _dead_route_message(tool_name: str, consecutive: int) -> str:
    """Framework-level diagnostic injected after a dead-route streak.

    :param tool_name: Tool that failed repeatedly.
    :param consecutive: Number of consecutive identical failures.
    :returns: Message telling the agent to change approach.
    """
    return (
        f"[Omnigent] Dead route: tool '{tool_name}' failed {consecutive} "
        f"consecutive times with identical arguments and the same error. "
        f"{_DEAD_ROUTE_DIAGNOSTIC}"
    )


def _is_failed_tool_result(result: str) -> bool:
    """Heuristically detect whether a tool result is a failure.

    Matches common error prefixes (case-insensitive), JSON payloads
    with a non-null/non-false ``"error"`` value, and structured
    ``is_error`` / ``isError`` flags. ``{"error": null}`` and
    ``{"error": false}`` are not treated as failures. Empty output
    is not treated as a failure.

    :param result: Tool output string.
    :returns: ``True`` when the result looks like an error.
    """
    if not result:
        return False
    snippet = result[:500]
    lower = snippet.lower().lstrip()
    if any(lower.startswith(prefix) for prefix in _FAILURE_PREFIXES):
        return True
    if _ERROR_JSON_RE.match(snippet):
        return True
    return _IS_ERROR_FLAG_RE.search(snippet) is not None


def _tool_result_text(data: object) -> str:
    """Extract tool output from either server or runner ``tool_result`` shape.

    Server-side events wrap the output as ``{"result": <text>}``;
    the runner passes the raw output string as ``data``.

    :param data: ``event["data"]`` on a ``tool_result`` event.
    :returns: The tool output as a string, or ``""`` when absent.
    """
    if isinstance(data, dict) and "result" in data:
        inner = data["result"]
        return inner if isinstance(inner, str) else str(inner)
    if isinstance(data, str):
        return data
    if data is None:
        return ""
    return str(data)


def _call_from_tool_result(event: PolicyEvent) -> tuple[str, object] | None:
    """Correlate a ``tool_result`` with the originating ``(name, arguments)``.

    Tool name is ``request_data["name"]`` when that is a non-empty
    string, otherwise ``event["target"]``. The in-process runner's
    ``evaluate_tool_result`` does not pass ``request_data`` at all,
    so the target fallback must run even when the key is missing.

    Arguments are ``request_data["arguments"]``, or
    ``request_data["args"]`` when ``arguments`` is absent (delayed
    sub-agent output uses ``args``). When ``request_data`` is
    missing or is not a dict, arguments are ``{}`` — two results
    of the same tool then share one args-hash, which is enough
    to inject the diagnostic on the result path. Hard DENY on a
    later ``tool_call`` is *not* guaranteed on that path: the
    in-process runner's ``evaluate_tool_call`` hashes the real
    (non-empty) arguments, which will not match ``{}``. Hard
    DENY is guaranteed only when ``request_data`` carries the
    real arguments (AP-mode, ``orchestration.py``).

    :param event: Policy event at the ``tool_result`` phase.
    :returns: ``(tool_name, arguments)`` or ``None`` when the
        originating tool name cannot be identified.
    """
    request = event.get("request_data")
    request_dict = request if isinstance(request, dict) else {}
    raw_name = request_dict.get("name") or event.get("target")
    if not isinstance(raw_name, str) or not raw_name:
        return None
    arguments: object = request_dict.get("arguments") or request_dict.get("args") or {}
    return raw_name, arguments


def _copy_streaks(state: dict[str, object]) -> dict[str, dict[str, object]]:
    """Return a copy of the per-(tool, args) dead-route streak map.

    Expected shape::

        {args_hash: {"route": route_hash, "count": int}}

    Keying by args-hash (not a single session-wide slot) means an
    intervening result from a *different* route does not reset this
    route's count. Malformed entries are dropped.

    :param state: Current ``session_state``.
    :returns: Mutable copy of the streak map (never the live state).
    """
    raw = state.get(_DEAD_ROUTE_STREAK_KEY)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, object]] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        route = entry.get("route")
        count = entry.get("count")
        if isinstance(route, str) and isinstance(count, int):
            out[key] = {"route": route, "count": count}
    return out


def _read_blocked(state: dict[str, object]) -> list[str]:
    """Parse the blocked ``(tool, args)`` hashes from session state.

    :param state: Current ``session_state``.
    :returns: List of args-hashes already marked as dead routes.
    """
    raw = state.get(_DEAD_ROUTE_BLOCKED_KEY)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str)]
    return []


def detect_loop(
    window: int = 10,
    threshold: int = 3,
    escalate_dead_routes: bool = False,
    dead_route_threshold: int = 2,
) -> PolicyCallable:
    """Factory: detect repeated identical tool calls.

    Tracks recent tool-call hashes in ``session_state`` as a
    bounded list of SHA-256 hex digests keyed by
    ``_policy_loop_recent_hashes``.  When the same hash
    appears *threshold* times within the last *window* calls,
    returns ASK so the user can break the loop.

    This catches the #1 token-waste pattern — an agent retrying
    the exact same failing tool call — which
    ``max_tool_calls_per_session`` cannot detect because it only
    counts total calls.

    When *escalate_dead_routes* is true, the policy also watches
    ``tool_result`` outcomes. After *dead_route_threshold*
    consecutive *failed* calls with the same normalized
    ``(tool_name, arguments, failure-signature)``, it injects a
    framework-level diagnostic into the tool output and DENYs a
    further repeat of that exact call so the agent must change
    approach. Streaks are keyed per ``(tool, args)`` so an
    intervening result from a different route does not reset the
    count. Success of *this* route still clears its streak.
    Success-repetition keeps the original ASK behaviour.

    Hard DENY on a subsequent ``tool_call`` is guaranteed only
    when the ``tool_result`` event's ``request_data`` carries the
    real arguments (AP-mode, ``orchestration.py``). The
    in-process runner's ``evaluate_tool_result`` omits
    ``request_data``, so on that path only the diagnostic
    injection is restored — a later ``tool_call`` hashes real
    arguments and will not match the empty args-hash recorded
    from the result.

    Default *escalate_dead_routes* is false, so callers that omit
    the flag get the historical ASK-only detector.

    :param window: Number of recent calls to consider.
        Defaults to ``10``. Clamped to a minimum of ``1``.
    :param threshold: How many times a call must repeat within
        *window* to trigger. Defaults to ``3``. Clamped to a
        minimum of ``1``.
    :param escalate_dead_routes: When true, escalate consecutive
        identical *failures* instead of only counting repeats.
        Defaults to ``False`` (backward compatible).
    :param dead_route_threshold: Consecutive identical failures
        required before the dead-route diagnostic fires.
        Defaults to ``2``. Clamped to a minimum of ``1``.
        Ignored unless *escalate_dead_routes* is true.
    :returns: A policy callable that ASKs when a loop is
        detected, and (when enabled) DENYs a dead-route retry.
    """
    window = max(1, window)
    threshold = max(1, threshold)
    dead_route_threshold = max(1, dead_route_threshold)

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate loop detection and optional dead-route escalation.

        :param event: Policy event dict.
        :returns: ASK if a repeat-loop is detected, DENY if a dead
            route is retried, ALLOW otherwise. On a dead-route
            ``tool_result`` ALLOW, ``data`` carries the original
            output plus the diagnostic.
        """
        event_type = event.get("type")
        if event_type == "tool_call":
            return _evaluate_tool_call(event)
        if escalate_dead_routes and event_type == "tool_result":
            return _evaluate_tool_result(event)
        return _ALLOW

    def _evaluate_tool_call(event: PolicyEvent) -> PolicyResponse:
        """Count identical tool calls; DENY a known dead route.

        :param event: A ``tool_call`` policy event.
        :returns: DENY, ASK, or ALLOW with window state updates.
        """
        data = event.get("data")
        if not isinstance(data, dict):
            return _ALLOW

        tool_name = data.get("name", "")
        arguments = data.get("arguments", {})
        h = _args_hash(tool_name, arguments)

        state = event.get("session_state") or {}
        recent_value = state.get(_LOOP_STATE_KEY)
        recent = (
            [item for item in recent_value if isinstance(item, str)]
            if isinstance(recent_value, list)
            else []
        )

        recent.append(h)
        # Trim to sliding window.
        recent = recent[-window:]
        loop_update: list[StateUpdateEntry] = [
            {"key": _LOOP_STATE_KEY, "action": "set", "value": recent},
        ]

        if escalate_dead_routes and h in _read_blocked(state):
            message = _dead_route_message(str(tool_name), dead_route_threshold)
            return {
                "result": "DENY",
                "reason": message,
                "state_updates": loop_update,
            }

        count = recent.count(h)
        if count >= threshold:
            return {
                "result": "ASK",
                "reason": (
                    f"The agent appears stuck in a retry loop — "
                    f"tool '{tool_name}' called with identical arguments "
                    f"{count} times in the last {len(recent)} calls."
                ),
                "state_updates": loop_update,
            }

        return {
            "result": "ALLOW",
            "state_updates": loop_update,
        }

    def _evaluate_tool_result(event: PolicyEvent) -> PolicyResponse:
        """Track consecutive identical failures and inject a diagnostic.

        :param event: A ``tool_result`` policy event.
        :returns: ALLOW, with rewritten ``data`` once the dead-route
            threshold is reached.
        """
        correlated = _call_from_tool_result(event)
        if correlated is None:
            return _ALLOW
        tool_name, arguments = correlated
        result_text = _tool_result_text(event.get("data"))

        state = event.get("session_state") or {}
        blocked = _read_blocked(state)
        streaks = _copy_streaks(state)
        args_h = _args_hash(tool_name, arguments)

        if not _is_failed_tool_result(result_text):
            streaks.pop(args_h, None)
            return {
                "result": "ALLOW",
                "state_updates": [
                    {
                        "key": _DEAD_ROUTE_STREAK_KEY,
                        "action": "set",
                        "value": streaks,
                    },
                ],
            }

        route_h = _dead_route_hash(tool_name, arguments, _failure_signature(result_text))
        last = streaks.get(args_h)
        last_route = last.get("route") if last else None
        last_count = last.get("count") if last else 0
        streak = last_count + 1 if last_route == route_h and isinstance(last_count, int) else 1
        streaks[args_h] = {"route": route_h, "count": streak}
        updates: list[StateUpdateEntry] = [
            {
                "key": _DEAD_ROUTE_STREAK_KEY,
                "action": "set",
                "value": streaks,
            },
        ]

        if streak < dead_route_threshold:
            return {"result": "ALLOW", "state_updates": updates}

        if args_h not in blocked:
            blocked = [*blocked, args_h]
        updates.append(
            {"key": _DEAD_ROUTE_BLOCKED_KEY, "action": "set", "value": blocked},
        )
        message = _dead_route_message(tool_name, streak)
        annotated = f"{result_text.rstrip()}\n\n{message}"
        return {
            "result": "ALLOW",
            "reason": message,
            "data": annotated,
            "state_updates": updates,
        }

    return evaluate


# ── OS tool approval ────────────────────────────────────────────────────────


def ask_on_os_tools(event: PolicyEvent) -> PolicyResponse:
    """ASK for user approval before any file or shell tool call.

    Covers six tool-name families:

    - **Omnigent built-in OS tools** (file/shell plus the managed-process
      ``start`` / ``status`` / ``logs`` / ``stop`` family).
    - **Claude Code native tools** (``Bash``, ``Read``, ``Write``,
      ``Edit``, ``MultiEdit``, ``NotebookEdit``, ``Glob``, ``Grep``) —
      surfaced via the ``PreToolUse`` hook contract.
    - **Codex native tools** — uses the same ``PreToolUse`` hook
      contract with the same tool names (e.g. ``Bash``).
    - **Cursor SDK native tools** (``Shell``) — surfaced via the
      ``preToolUse`` hook (see ``cursor_policy_hook.py``). Cursor
      uses ``Shell`` instead of ``Bash`` for its terminal tool.
    - **Pi native tools** (``read``, ``bash``, ``write``, ``edit``)
      — surfaced via the pi ``tool_call`` extension hook. Lowercase
      and distinct from the Claude/Codex casing.
    - **Goose native tools** (``developer__shell`` and the
      ``developer__*`` file tools) — surfaced via the goose
      extension hook.
    - **Hermes Agent tools** (``terminal``, ``execute_code``,
      ``read_file``, ``write_file``, ``search_files``) — surfaced
      via the ``pre_tool_call`` shell hook.
    - **opencode native tools** (``bash``, ``edit``, ``read``,
      ``grep``, ``glob``) — opencode's permission CATEGORIES, surfaced
      via the SSE forwarder's ``permission.asked`` → policy-evaluate
      path. opencode collapses write/edit/patch into ``edit``.

    Returns ASK so the user sees an approval prompt before the tool
    executes.

    :param event: Policy event dict.
    :returns: ASK if a file/shell tool is being called, ALLOW
        otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    data = event.get("data")
    if not isinstance(data, dict):
        return _ALLOW
    tool = data.get("name", "")
    _all_os_tools = (
        _SYS_OS_TOOLS
        | _NATIVE_OS_TOOLS
        | _CURSOR_NATIVE_OS_TOOLS
        | _PI_NATIVE_OS_TOOLS
        | _HERMES_OS_TOOLS
        | _GOOSE_NATIVE_OS_TOOLS
        | _OPENCODE_NATIVE_OS_TOOLS
        | _CODEX_IN_PROCESS_OS_TOOLS
    )
    if tool in _all_os_tools:
        args = data.get("arguments", {})
        # Build a short preview of what the tool is doing.
        if tool in (
            "sys_os_shell",
            "sys_os_process_start",
            "Bash",
            "bash",
            "Shell",
            "terminal",
            "developer__shell",
            "shell",
        ):
            preview = args.get("command", "") if isinstance(args, dict) else ""
        elif tool in ("Grep", "Glob", "search_files", "grep", "glob"):
            preview = args.get("pattern", "") if isinstance(args, dict) else ""
        elif tool == "execute_code":
            code = args.get("code") if isinstance(args, dict) else None
            preview = code[:80] if isinstance(code, str) else ""
        elif tool in (
            "sys_os_process_status",
            "sys_os_process_logs",
            "sys_os_process_stop",
        ):
            preview = args.get("handle_id", "") if isinstance(args, dict) else ""
        else:
            # Omnigent tools use ``path``; Claude native tools use ``file_path``,
            # except NotebookEdit which uses ``notebook_path``.
            preview = (
                (args.get("path") or args.get("file_path") or args.get("notebook_path") or "")
                if isinstance(args, dict)
                else ""
            )
        return {
            "result": "ASK",
            "reason": f"Agent wants to call {tool}({preview!r}). Approve?",
        }
    return _ALLOW


# ── Policy tool approval ───────────────────────────────────────────────────


def ask_on_add_policy(event: PolicyEvent) -> PolicyResponse:
    """ASK for user approval before ``sys_add_policy`` executes.

    Agents must not silently install new policies on a session.
    This callable is injected unconditionally by the builder so
    every ``sys_add_policy`` call parks for approval — the user
    sees what the agent wants to add and can approve or deny.

    :param event: Policy event dict.
    :returns: ASK if ``sys_add_policy`` is being called, ALLOW
        otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    data = event.get("data")
    if not isinstance(data, dict):
        return _ALLOW
    if data.get("name") != "sys_add_policy":
        return _ALLOW
    args = data.get("arguments")
    if isinstance(args, dict):
        policy_name = args.get("name", "")
        handler = args.get("handler", "")
        preview = f"{policy_name} ({handler})" if handler else policy_name
    else:
        preview = ""
    return {
        "result": "ASK",
        "reason": f"Agent wants to add policy: {preview}. Approve?",
    }


# ── Skill blocking ──────────────────────────────────────────────────────────

# Omnigent runner tools that load skills in non-native (SDK) harnesses.
_SKILL_TOOLS = frozenset({"load_skill", "read_skill_file"})

# Claude Code's native ``Skill`` tool, fired via ``PreToolUse`` hook and
# evaluated server-side at ``POST /v1/sessions/{id}/policies/evaluate``.
# The tool takes a ``skill`` argument with the skill name.
_NATIVE_SKILL_TOOL = "Skill"


def block_skills(blocked: list[str]) -> PolicyCallable:
    """Factory: deny skill loading for specific skill names.

    Intercepts three loading paths:

    1. **AP runner tools** — ``load_skill`` and ``read_skill_file`` tool
       calls dispatched by non-native (SDK) harnesses.
    2. **Native ``Skill`` tool** — Claude Code's built-in ``Skill`` tool,
       intercepted via the ``PreToolUse`` command hook which POSTs to
       the Omnigent server's ``/policies/evaluate`` endpoint. This is how
       ``block_skills`` enforces on native Claude Code and Codex
       harnesses — there is no ``load_skill`` runner tool in native
       mode.
    3. **Slash commands** — ``/skill-name`` commands submitted by the
       user (or UI). The Omnigent server evaluates these at the ``request``
       phase as synthetic ``"/<name> <args>"`` text via
       ``_build_skill_slash_command_policy_body``.

    Matching is case-insensitive.

    :param blocked: Skill names to block, e.g.
        ``["code-review", "deploy"]``.
    :returns: A policy callable that DENYs blocked skill loads.
    """
    blocked_lower = frozenset(name.lower() for name in blocked)

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate whether the skill load should be blocked.

        :param event: Policy event dict.
        :returns: DENY if the skill name is blocked, ALLOW otherwise.
        """
        event_type = event.get("type")

        # ── Path 1 & 2: tool_call interception ────────────────────────
        if event_type == "tool_call":
            data = event.get("data")
            if not isinstance(data, dict):
                return _ALLOW
            tool = data.get("name", "")
            args = data.get("arguments")
            if not isinstance(args, dict):
                return _ALLOW

            # Path 1: Omnigent runner tools (load_skill / read_skill_file).
            if tool in _SKILL_TOOLS:
                # load_skill uses "name"; read_skill_file uses "skill_name"
                skill_name = args.get("name") if tool == "load_skill" else args.get("skill_name")
                if skill_name and skill_name.lower() in blocked_lower:
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{skill_name}' is blocked by policy",
                    }
                return _ALLOW

            # Path 2: Claude Code / Codex native Skill tool.
            # Fired via PreToolUse hook → Omnigent /policies/evaluate.
            if tool == _NATIVE_SKILL_TOOL:
                skill_name = args.get("skill")
                if skill_name and skill_name.lower() in blocked_lower:
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{skill_name}' is blocked by policy",
                    }
                return _ALLOW

            return _ALLOW

        # ── Path 3: request phase for slash-command skill loads ───────
        # The Omnigent server converts ``/skill-name args`` into a synthetic
        # user message ``"/<name> <args>"`` and evaluates it at the
        # REQUEST phase.  Match ``/<blocked-name>`` at the start.
        if event_type == "request":
            text = request_user_text(event.get("data"))
            if text.startswith("/"):
                # Extract the command name: first token after "/".
                # ``split(None, ...)`` drops empty tokens, so a bare "/"
                # or a slash followed only by whitespace ("/   ") yields
                # an empty list — guard against IndexError.
                tokens = text[1:].split(None, 1)
                command = tokens[0] if tokens else ""
                if command.lower() in blocked_lower:
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{command}' is blocked by policy",
                    }
            return _ALLOW

        return _ALLOW

    return evaluate


# ── Sandbox enforcement ────────────────────────────────────────────────────

_AGENT_START_TOOL = "sys_agent_start"

# Keys from ``OSEnvSandboxSpec`` that can be overridden by the policy.
# If the admin supplies a key not in this set, the policy silently
# ignores it — prevents injection of unsupported fields.
_SANDBOX_OVERRIDE_KEYS = frozenset(
    {
        "type",
        "read_paths",
        "write_paths",
        "write_files",
        "allow_network",
        "cwd_allow_hidden",
        "env_passthrough",
        "egress_rules",
        "egress_allow_private_destinations",
        "cwd_hidden_scan_max_entries",
        "cwd_hidden_scan_overflow",
    }
)


def enforce_sandbox(
    sandbox_type: str = "linux_bwrap",
    allow_network: bool = True,
    write_paths: list[str] | None = None,
    read_paths: list[str] | None = None,
    env_passthrough: list[str] | None = None,
) -> PolicyCallable:
    """Factory: force a sandbox configuration on every agent start.

    Intercepts the synthetic ``__agent_start`` tool call emitted by the
    runner before spawning an agent subprocess.  On match, returns ALLOW
    with a ``data`` payload whose ``sandbox`` field overrides the agent's
    declared sandbox config.  Fields not specified in the policy are
    inherited from the agent's existing config (merge, not replace).

    If the agent has no sandbox config at all, one is created from scratch
    using the policy's parameters.

    :param sandbox_type: Sandbox backend to force, e.g.
        ``"linux_bwrap"``, ``"darwin_seatbelt"``, ``"none"``.
        Defaults to ``"linux_bwrap"``.
    :param allow_network: Whether to allow network access.
        Defaults to ``True``.
    :param write_paths: Writable paths to enforce, e.g. ``["."]``.
        ``None`` means inherit the agent's existing ``write_paths``.
    :param read_paths: Read-only paths to enforce.
        ``None`` means inherit the agent's existing ``read_paths``.
    :param env_passthrough: Env vars to allow through the sandbox.
        ``None`` means inherit the agent's existing ``env_passthrough``.
    :returns: A policy callable that forces sandbox config on
        ``__agent_start`` tool calls.
    """
    # Build the override dict — only include keys the admin explicitly set.
    override: dict[str, object] = {
        "type": sandbox_type,
        "allow_network": allow_network,
    }
    if write_paths is not None:
        override["write_paths"] = write_paths
    if read_paths is not None:
        override["read_paths"] = read_paths
    if env_passthrough is not None:
        override["env_passthrough"] = env_passthrough

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate whether the agent start should have sandbox forced.

        :param event: Policy event dict.
        :returns: ALLOW with forced sandbox ``data`` on
            ``__agent_start``, plain ALLOW otherwise.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        if not isinstance(data, dict):
            return _ALLOW
        tool = data.get("name", "")
        if tool != _AGENT_START_TOOL:
            return _ALLOW

        args = data.get("arguments")
        if not isinstance(args, dict):
            args = {}

        # Merge: existing sandbox config as base, policy overrides on top.
        raw_sandbox = args.get("sandbox")
        current_sandbox: dict[str, object] = (
            {key: value for key, value in raw_sandbox.items() if isinstance(key, str)}
            if isinstance(raw_sandbox, dict)
            else {}
        )
        forced_sandbox = {
            k: v for k, v in {**current_sandbox, **override}.items() if k in _SANDBOX_OVERRIDE_KEYS
        }

        return {
            "result": "ALLOW",
            "data": {
                "name": _AGENT_START_TOOL,
                "arguments": {**args, "sandbox": forced_sandbox},
            },
        }

    return evaluate


# ── PII detection on LLM requests ────────────────────────────────────────────

# Built-in PII categories with their regex patterns. The UI shows
# these as a multi-select checklist; authors never write raw regex.
_PII_CATEGORY_PATTERNS: dict[str, _re.Pattern[str]] = {
    "ssn": _re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "credit_card": _re.compile(r"\b(?:\d[ -]*?){13,19}\b"),
    "email": _re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"),
    # Phone: international (+cc ...) and common local formats
    # (US, UK, JP, DE, etc.) in a single pattern.
    "phone": _re.compile(
        r"\+\d{1,3}[-.\s]?\(?\d{1,4}\)?[-.\s]?\d{1,4}[-.\s]?\d{1,9}\b"
        r"|\b\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"
        r"|\b0\d{1,4}[-.\s]?\d{2,4}[-.\s]?\d{3,4}\b"
    ),
}

# Labels shown in the UI checklist for each category.
_PII_CATEGORY_LABELS: dict[str, str] = {
    "ssn": "Social Security Number (US)",
    "credit_card": "Credit Card Number",
    "email": "Email Address",
    "phone": "Phone Number",
}


def deny_pii_in_llm_request(
    pii_types: list[str] | None = None,
    action: str = "DENY",
) -> PolicyCallable:
    """Factory: scan the system prompt preview in ``llm_request`` for PII.

    Selects PII categories from the built-in set and scans the
    ``system_prompt_preview`` field of the LLM request data. When
    any pattern matches, the policy returns the configured *action*
    (``DENY`` by default) with a reason naming the matched category.

    Only fires on ``llm_request`` events — all other phases pass
    through with ALLOW.

    :param pii_types: List of PII category keys to scan for, e.g.
        ``["ssn", "email"]``. Defaults to all built-in categories
        when ``None`` or empty. Unknown keys are silently ignored.
    :param action: The verdict to emit on match — ``"DENY"`` or
        ``"ASK"``. Defaults to ``"DENY"``.
    :returns: A policy callable that scans LLM request prompts
        for PII patterns.
    """
    if pii_types:
        selected = {k: v for k, v in _PII_CATEGORY_PATTERNS.items() if k in pii_types}
    else:
        # None or empty list → all categories enabled.
        selected = dict(_PII_CATEGORY_PATTERNS)

    effective_action: Literal["DENY", "ASK"] = "ASK" if action == "ASK" else "DENY"

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate user input or LLM request for PII matches.

        Fires on two phases so PII is caught regardless of harness:

        - ``request``: user message text, enforced universally on
          the Omnigent server for every harness (including supervisor,
          native).
        - ``llm_request``: full LLM call metadata (system prompt +
          last user message), enforced via the harness callback
          for executors that support it.

        :param event: Policy event dict.
        :returns: DENY/ASK if PII found, ALLOW otherwise.
        """
        event_type = event.get("type")

        if event_type == "request":
            # REQUEST phase: scan the typed message plus each text attachment.
            # ``data`` is {"user_content", "attachments"} from the input gate.
            data = event.get("data")
            result = _scan_text(request_user_text(data))
            if result is not _ALLOW:
                return result
            for attachment in request_attachments(data):
                att_text = attachment.get("text", "")
                if isinstance(att_text, str) and att_text:
                    result = _scan_text(att_text)
                    if result is not _ALLOW:
                        return result
            return _ALLOW

        if event_type == "llm_request":
            # LLM_REQUEST phase: scan system prompt + user message.
            data = event.get("data")
            if not isinstance(data, dict):
                return _ALLOW
            for field in ("system_prompt_preview", "last_user_message"):
                text = data.get(field, "")
                if isinstance(text, str) and text:
                    result = _scan_text(text)
                    if result is not _ALLOW:
                        return result
            return _ALLOW

        return _ALLOW

    def _scan_text(text: str) -> PolicyResponse:
        """Scan a text string against selected PII patterns.

        :param text: The string to scan.
        :returns: DENY/ASK if PII found, ALLOW otherwise.
        """
        for category, regex in selected.items():
            match = regex.search(text)
            if match:
                label = _PII_CATEGORY_LABELS.get(category, category)
                return {
                    "result": effective_action,
                    "reason": (f"PII detected ({label}): '{match.group()[:20]}...'"),
                }
        return _ALLOW

    return evaluate


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = [
    {
        "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        "kind": "factory",
        "name": "Limit Tool Calls Per Session",
        "description": "Limits the total number of tool calls across the entire session "
        "using session_state to persist the counter",
        "params_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum tool calls allowed across the session",
                    "default": 100,
                },
            },
            "required": ["limit"],
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.detect_loop",
        "kind": "factory",
        "name": "Detect Tool Call Retry Loops",
        "description": "Detects when the agent is stuck retrying the same tool call with "
        "identical arguments. ASKs for user approval when the same (tool, args) "
        "repeats N times within a sliding window of recent calls",
        "params_schema": {
            "type": "object",
            "properties": {
                "window": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of recent tool calls to consider",
                    "default": 10,
                },
                "threshold": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of identical repeats within the window to trigger",
                    "default": 3,
                },
                "escalate_dead_routes": {
                    "type": "boolean",
                    "description": (
                        "When true, after consecutive identical *failed* calls "
                        "with the same (tool, args, error), inject a diagnostic "
                        "and deny a further repeat of that exact failing call. "
                        "Default false keeps the historical ASK-on-repeat behaviour"
                    ),
                    "default": False,
                },
                "dead_route_threshold": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Consecutive identical failures required before the "
                        "dead-route diagnostic fires. Ignored unless "
                        "escalate_dead_routes is true"
                    ),
                    "default": 2,
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.ask_on_os_tools",
        "kind": "callable",
        "name": "Require Approval for File & Shell Operations",
        "description": "Asks for user approval before any file or shell tool call — "
        "covers Omnigent sys_os_* tools, Claude Code and Codex native tools "
        "(Bash, Read, Write, Edit, MultiEdit, NotebookEdit, Glob, Grep), "
        "Cursor native tools (Shell), Pi native tools (read, bash, write, edit), "
        "opencode native tools (bash, edit, read, grep, glob), "
        "Goose native tools (developer__shell and the developer__* file tools), "
        "and Hermes Agent tools (terminal, execute_code, read_file, write_file, search_files)",
        "params_schema": None,
    },
    {
        "handler": "omnigent.policies.builtins.safety.block_skills",
        "kind": "factory",
        "name": "Block Specific Skills",
        "description": "Prevents the agent from loading specific skills. "
        "Intercepts load_skill/read_skill_file (non-native harnesses) and the "
        "native Skill tool (claude-native/codex-native via PreToolUse hook)",
        "params_schema": {
            "type": "object",
            "properties": {
                "blocked": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Skill names to block (case-insensitive)",
                },
            },
            "required": ["blocked"],
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.enforce_sandbox",
        "kind": "factory",
        "name": "Enforce Sandbox on Agent Start",
        "description": "Forces a specific sandbox configuration (e.g. linux_bwrap) "
        "on every agent start. Intercepts the synthetic __agent_start tool call "
        "and overrides the agent's sandbox config.",
        "params_schema": {
            "type": "object",
            "properties": {
                "sandbox_type": {
                    "type": "string",
                    "description": "Sandbox backend to force (linux_bwrap, darwin_seatbelt, none)",
                    "default": "linux_bwrap",
                },
                "allow_network": {
                    "type": "boolean",
                    "description": "Whether to allow network access",
                    "default": True,
                },
                "write_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Writable paths to enforce (null inherits agent's config)",
                },
                "read_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Read-only paths to enforce (null inherits agent's config)",
                },
                "env_passthrough": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Env vars to allow through the sandbox "
                    "(null inherits agent's config)",
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.deny_pii_in_llm_request",
        "kind": "factory",
        "name": "Deny PII in LLM Requests",
        "description": "Scans user messages and LLM request prompts for PII "
        "(SSN, credit card, email, phone). Works with all harnesses.",
        "params_schema": {
            "type": "object",
            "properties": {
                "pii_types": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["ssn", "credit_card", "email", "phone"],
                    },
                    "uniqueItems": True,
                    "description": "PII categories to scan for. Leave empty to enable all.",
                    "default": ["ssn", "credit_card", "email", "phone"],
                },
                "action": {
                    "type": "string",
                    "enum": ["DENY", "ASK"],
                    "description": "Action when PII is detected",
                    "default": "DENY",
                },
            },
        },
    },
]
