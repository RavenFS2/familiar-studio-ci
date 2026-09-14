"""Structural parity pins for the runner's tool-dispatch tables.

The platform's recurring failure class: a builtin gets a schema and a
registry entry, lands in ``_ALL_LOCAL_TOOLS`` — and no ``execute_tool``
branch ever consumes it, so every runtime call dies with "not in local
dispatch table" while unit tests stay green (the FS-LEARN-RESEARCH-01
review blocker, twice). These tests make that class un-shippable:
advertising a tool set locally REQUIRES a guard that dispatches it, and
relay-advertised builtins must be a subset of the locally-dispatchable
set. Gate-the-registration doctrine adapted from HKUDS/CLI-Anything
(Apache-2.0), where packaging is blocked until the installed command
passes a subprocess test.
"""

from __future__ import annotations

import inspect
import re

from omnigent.runner import tool_dispatch


def _module_source() -> str:
    return inspect.getsource(tool_dispatch)


def _all_local_member_sets() -> list[str]:
    """Names of the ``_*_TOOLS`` sets unioned into ``_ALL_LOCAL_TOOLS``.

    Parsed from source (the union is a static expression) so a set added
    to the union tomorrow is covered automatically — no hand-kept list.
    """
    source = _module_source()
    match = re.search(r"_ALL_LOCAL_TOOLS = \((?P<body>[^)]+)\)", source)
    assert match is not None, "_ALL_LOCAL_TOOLS union expression not found"
    names = re.findall(r"_[A-Z0-9_]+_TOOLS", match.group("body"))
    assert names, "no member sets parsed from _ALL_LOCAL_TOOLS"
    return names


# Sets that are unioned into _ALL_LOCAL_TOOLS on purpose WITHOUT a runner
# dispatch guard: the server intercepts these BEFORE its executor's
# runner-already-handled skip. sys_advise_models is handled in
# omnigent/server/routes/_sessions/orchestration.py (the explicit
# ``namespaced_name in ("sys_advise_models", ...)`` intercept). Adding a
# name here requires citing the intercept that owns it.
_SERVER_INTERCEPTED_SETS = frozenset({"_ADVISE_MODELS_TOOLS"})


def test_every_local_tool_set_has_a_dispatch_guard() -> None:
    """
    Every set unioned into ``_ALL_LOCAL_TOOLS`` must be consumed by a
    membership guard (``in _THAT_SET``) somewhere in the module — or be a
    pinned, documented server-intercept exception.

    ``should_dispatch_locally`` answers from the union, and the server-side
    executor SKIPS any tool the union claims — so a set that is unioned but
    never guarded is a black hole: the runner claims the call and then falls
    through to the "not in local dispatch table" error while the server
    refuses to touch it. Exactly how memory_manage/github_trending shipped
    broken the first time.
    """
    source = _module_source()
    member_sets = _all_local_member_sets()
    unguarded = [
        name
        for name in member_sets
        # The union expression itself contains the name; a guard is a
        # *membership test* against it anywhere else in the module.
        if not re.search(rf"in {name}\b", source)
    ]
    surprises = sorted(set(unguarded) - _SERVER_INTERCEPTED_SETS)
    assert not surprises, (
        f"tool sets advertised in _ALL_LOCAL_TOOLS but never membership-guarded: "
        f"{surprises} — every advertised set needs an execute_tool dispatch branch "
        "(or a documented entry in _SERVER_INTERCEPTED_SETS citing its intercept)"
    )
    # Keep the exception pin honest: every allowlisted name must still be a
    # real member of the union AND still lack a guard (else the pin is stale).
    stale = sorted(_SERVER_INTERCEPTED_SETS - set(unguarded))
    assert not stale, f"stale _SERVER_INTERCEPTED_SETS entries (now guarded or gone): {stale}"
    assert set(member_sets) >= _SERVER_INTERCEPTED_SETS


# Relay-advertised builtins that are deliberately NOT runner-local: the
# browser bridge executes them server-side (omnigent/server/routes/sessions/
# routes_browser.py); the relay forwards them and the runner never claims
# them. Adding a name here requires citing the server executor that owns it.
_SERVER_EXECUTED_RELAY_TOOLS = frozenset(
    {
        "browser_click",
        "browser_navigate",
        "browser_screenshot",
        "browser_snapshot",
        "browser_type",
    }
)


def test_native_relay_builtins_are_dispatchable_somewhere() -> None:
    """
    ``_NATIVE_RELAY_BUILTIN_TOOLS`` ⊆ ``_ALL_LOCAL_TOOLS`` ∪ the pinned
    server-executed browser set: a builtin the native relay advertises to
    vendor CLIs must have a real executor on one side, or every
    native-harness call to it is dead on arrival. A new relay tool that is
    neither locally dispatched nor consciously pinned as server-executed
    fails here — the decision must be explicit.
    """
    relay = tool_dispatch._NATIVE_RELAY_BUILTIN_TOOLS
    local = tool_dispatch._ALL_LOCAL_TOOLS
    orphans = sorted(relay - local - _SERVER_EXECUTED_RELAY_TOOLS)
    assert not orphans, f"relay-advertised tools with no known executor: {orphans}"
    # Keep the pin honest: every pinned server-side tool is still relay-
    # advertised and still not local.
    stale = sorted(
        name for name in _SERVER_EXECUTED_RELAY_TOOLS if name not in relay or name in local
    )
    assert not stale, f"stale _SERVER_EXECUTED_RELAY_TOOLS entries: {stale}"


def test_learning_loop_builtins_stay_wired() -> None:
    """
    Regression pins for the exact FS-LEARN-RESEARCH-01 blockers: the
    memory and research builtins must stay BOTH locally dispatchable and
    relay-advertised — dropping either membership silently reverts the
    fix slice.
    """
    local = tool_dispatch._ALL_LOCAL_TOOLS
    relay = tool_dispatch._NATIVE_RELAY_BUILTIN_TOOLS
    for name in ("memory_manage", "github_trending"):
        assert name in local, f"{name} fell out of _ALL_LOCAL_TOOLS"
    assert "memory_manage" in relay, "memory_manage fell out of the native relay set"
