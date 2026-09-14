"""What a harness lets its model *do* with a task, so work is never handed to a
worker that cannot do it.

Dogfood 2026-09-03: a visual task was dispatched to a Grok ACP seat that has no
image view — it read PNG bytes as UTF-8 and could not analyse a single frame,
while the model catalog happily listed Grok's models. The catalog answers
"which models exist"; this module answers "can this seat look at an image,
run a shell, touch files".

Sources, in order: the declared :class:`~omnigent.harness_capabilities.HarnessCapabilities`
record when a harness has one (``images`` → ``vision``, ``shell_tool_name`` →
``shell``), then a conservative static table per harness family. A capability
is claimed only when it is known; an unknown harness claims nothing.

Consumers: ``sys_list_models`` (``tool_capabilities`` per worker row),
``sys_session_send`` (a dispatch declaring ``requires`` is refused when the
target lacks one, naming the seats that have it) and Smart Routing (candidate
harnesses lacking a required capability are dropped).
"""

from __future__ import annotations

from collections.abc import Iterable

__all__ = [
    "KNOWN_TASK_CAPABILITIES",
    "capable_subagents",
    "missing_task_capabilities",
    "normalize_required_capabilities",
    "task_capabilities_for_harness",
    "task_capability_family",
]

#: The vocabulary a dispatch may require.
KNOWN_TASK_CAPABILITIES: frozenset[str] = frozenset({"vision", "shell", "filesystem"})

_CODING = frozenset({"shell", "filesystem"})

#: Static, conservative table by harness family; the declared registry record
#: (when present) refines ``vision`` and ``shell``.
_FAMILY_CAPABILITIES: dict[str, frozenset[str]] = {
    "claude": _CODING | {"vision"},
    "codex": _CODING | {"vision"},
    "gemini": _CODING | {"vision"},
    "cursor": _CODING,
    "opencode": _CODING,
    "pi": _CODING,
    "kiro": _CODING,
    # Grok over ACP has no working image view (dogfood 2026-09-03).
    "grok": _CODING,
    "goose": _CODING,
    "qwen": _CODING,
    "antigravity": _CODING,
    "hermes": _CODING,
    "kimi": _CODING,
    # Omnigent's own in-process executor family drives Claude models.
    "omnigent": _CODING | {"vision"},
}

_FAMILY_ALIASES: dict[str, str] = {
    "claude-sdk": "claude",
    "claude-native": "claude",
    "claude_code": "claude",
    "codex-native": "codex",
    "gemini-native": "gemini",
    "cursor-native": "cursor",
    "opencode-native": "opencode",
    "pi-native": "pi",
    "kiro-native": "kiro",
    "grok-acp": "grok",
    "xai": "grok",
    "goose-native": "goose",
    "qwen-native": "qwen",
    "antigravity-native": "antigravity",
    "agy": "antigravity",
    "hermes-native": "hermes",
    "kimi-native": "kimi",
}


def task_capability_family(harness: str | None) -> str | None:
    """
    Map a harness id to its capability family.

    :param harness: e.g. ``"codex-native"``, ``"grok"``, ``"claude-sdk"``.
    :returns: ``"codex"``, ``"grok"``, ``"claude"``, … or ``None`` when unknown.
    """
    if not isinstance(harness, str) or not harness:
        return None
    key = harness.strip().lower()
    if key in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[key]
    head = key.split("-", 1)[0].split("_", 1)[0]
    return head if head in _FAMILY_CAPABILITIES else None


def _declared_record(harness: str) -> object | None:
    """The registry's capability record for *harness* (or its native alias), if any."""
    try:
        from omnigent.harness_plugins import harness_capabilities
    except Exception:  # noqa: BLE001 — the registry is optional here
        return None
    records = harness_capabilities()
    for candidate in (harness, f"{harness}-native"):
        record = records.get(candidate)
        if record is not None:
            return record
    return None


def task_capabilities_for_harness(harness: str | None) -> frozenset[str]:
    """
    :param harness: A harness id.
    :returns: The task capabilities the harness is known to give its model;
        empty for an unknown harness (a claim we cannot back is not made).
    """
    family = task_capability_family(harness)
    caps = set(_FAMILY_CAPABILITIES.get(family, frozenset())) if family else set()
    record = _declared_record(harness) if isinstance(harness, str) else None
    if record is not None:
        images = getattr(record, "images", None)
        if images is True:
            caps.add("vision")
        elif images is False:
            caps.discard("vision")
        if getattr(record, "shell_tool_name", None):
            caps.add("shell")
    return frozenset(caps)


def normalize_required_capabilities(values: object) -> tuple[str, ...]:
    """
    Validate a caller's ``requires`` list.

    :param values: A list of capability names, e.g. ``["vision", "shell"]``.
    :returns: The de-duplicated tuple in caller order; empty for ``None``.
    :raises ValueError: If *values* is not a list of known capability names.
    """
    if values is None:
        return ()
    if isinstance(values, str) or not isinstance(values, list | tuple):
        raise ValueError(
            f"'requires' must be a list of capability names from {sorted(KNOWN_TASK_CAPABILITIES)}"
        )
    out: list[str] = []
    for value in values:
        name = value.strip().lower() if isinstance(value, str) else ""
        if name not in KNOWN_TASK_CAPABILITIES:
            raise ValueError(
                f"unknown capability {value!r}; expected one of {sorted(KNOWN_TASK_CAPABILITIES)}"
            )
        if name not in out:
            out.append(name)
    return tuple(out)


def missing_task_capabilities(harness: str | None, required: Iterable[str]) -> tuple[str, ...]:
    """
    :param harness: The candidate harness id.
    :param required: Capability names the task needs.
    :returns: The required capabilities *harness* does not provide, in order.
    """
    have = task_capabilities_for_harness(harness)
    return tuple(name for name in required if name not in have)


def capable_subagents(agent_spec: object, required: Iterable[str]) -> list[str]:
    """
    Names of the parent's sub-agents whose harness provides every capability.

    :param agent_spec: The parent agent spec (``sub_agents`` with ``name`` and
        an ``executor`` carrying the harness).
    :param required: Capability names the task needs.
    :returns: Sub-agent names, in declaration order.
    """
    from omnigent.model_catalog import spec_harness

    needed = tuple(required)
    out: list[str] = []
    for sub in getattr(agent_spec, "sub_agents", None) or []:
        name = getattr(sub, "name", None)
        if not isinstance(name, str) or not name:
            continue
        if not missing_task_capabilities(spec_harness(sub), needed):
            out.append(name)
    return out
