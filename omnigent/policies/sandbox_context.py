"""What a policy may assume about the session's OS sandbox.

A shell policy that trusts a command which *executes project code* (``python
scripts/gen.py``, ``npm test``, ``make``) is only sound when the OS sandbox
confines that code's writes to the worktree: the agent can edit the script
first and run it second, so "the file lives in the repository" is not a
boundary. The server stamps the session's sandbox posture into every policy
event's ``context`` (``context.sandbox``) from the agent spec, and policies
read it through :func:`confines_writes`.
"""

from __future__ import annotations

from typing import Any

__all__ = ["CONFINING_SANDBOX_TYPES", "confines_writes", "sandbox_context"]

#: ``OSEnvSandboxSpec.type`` values that confine the sandboxed process's
#: filesystem writes (bubblewrap on Linux, Seatbelt on macOS). ``"none"`` and
#: ``"caller_process"`` run with the host's own permissions.
CONFINING_SANDBOX_TYPES: frozenset[str] = frozenset({"linux_bwrap", "darwin_seatbelt"})


def sandbox_context(os_env: object | None) -> dict[str, Any]:
    """
    Summarize an agent's OS environment for the policy event context.

    :param os_env: The agent spec's ``os_env`` (an ``OSEnvSpec``-like object
        with an optional ``sandbox`` carrying ``type``), or ``None``.
    :returns: ``{"type": <sandbox type or "none">, "confines_writes": bool}``,
        e.g. ``{"type": "linux_bwrap", "confines_writes": True}``.
    """
    sandbox = getattr(os_env, "sandbox", None) if os_env is not None else None
    raw_type = getattr(sandbox, "type", None) if sandbox is not None else None
    sandbox_type = raw_type if isinstance(raw_type, str) and raw_type else "none"
    return {"type": sandbox_type, "confines_writes": sandbox_type in CONFINING_SANDBOX_TYPES}


def confines_writes(event_context: object) -> bool:
    """
    Whether a policy event says the session's sandbox confines writes.

    Absent, malformed or unknown information reads as *not confined*: a
    policy must never widen trust on a missing fact.

    :param event_context: ``event["context"]`` as handed to a function policy.
    :returns: ``True`` only for an explicit ``{"sandbox": {"confines_writes": True}}``.
    """
    if not isinstance(event_context, dict):
        return False
    sandbox = event_context.get("sandbox")
    return isinstance(sandbox, dict) and sandbox.get("confines_writes") is True
