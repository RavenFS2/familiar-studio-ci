"""Built-in *governance kernel* policy — puts a pure kernel on the path.

:mod:`omnigent.orchestration` holds deterministic, fail-closed decision
kernels (council composition, roster membership, startup chain, task
tier, team blueprint, delivery gate). They are pure by design and, apart
from the delivery gate, nothing in the runtime calls them: they are
reachable only through the ``python -m omnigent.orchestration.checker``
CLI, so they describe intent instead of constraining behaviour.

This policy is the declarative attachment. One entry names a kernel, says
**where each of its inputs lives in the runtime event**, and maps the
kernel's own outcomes onto the shared severity ladder. The verdict is
then a matter of one declared profile rather than of each kernel's taste:
assessment and decision stay apart
(:mod:`omnigent.orchestration.kernel_attachment`).

Declaring it::

    guardrails:
      policies:
        council_membership:
          type: function
          on: [tool_call]
          function:
            path: omnigent.policies.builtins.governance_kernels.governance_kernels_policy
            arguments:
              report_only: true
              ask_at: ELEVATED
              deny_at: CRITICAL
              kernels:
                - name: council_roster
                  path: omnigent.orchestration.council_roster.evaluate_peer_membership
                  applies_to_tools: [sys_session_send]
                  inputs:
                    caller_labels: context.labels
                    target_labels: data.arguments.target_labels
                  severity_by_outcome: {ALLOWED: CLEAR, DENIED: ELEVATED}

``report_only`` defaults to true, so attaching a kernel changes no
verdict until it has been watched: the full assessment — including the
action it *would* have taken — is written to ``session_state`` either
way. An input the event cannot supply is reported as ``unassessed`` with
the missing argument named, rather than passing as if the kernel had
approved.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

from omnigent.orchestration.kernel_attachment import (
    ACTION_ALLOW,
    GateAction,
    GateProfile,
    KernelBinding,
    evaluate_bindings,
)
from omnigent.policies.schema import PolicyEvent, PolicyResponse, StateUpdateEntry

# ── Constants ─────────────────────────────────────────────────────────────────

#: Default ``session_state`` key holding the latest assessment. Public: it
#: surfaces in the conversation's persisted state, and a reader (metric,
#: reflector, review) is expected to look for it there.
DEFAULT_GOVERNANCE_STATE_KEY = "governance_kernels"

#: Event types this policy judges. Other phases abstain untouched: the
#: kernels attached here decide about actions, and an action is a tool call.
_DEFAULT_EVENT_TYPES: tuple[str, ...] = ("tool_call",)

_KERNEL_KEYS = frozenset(
    {"name", "path", "inputs", "constants", "severity_by_outcome", "applies_to_tools"},
)

_ALLOW: PolicyResponse = {"result": "ALLOW"}


# ── Declaration parsing ───────────────────────────────────────────────────────


def _resolve_kernel(path: str, *, name: str) -> Any:  # type: ignore[explicit-any]
    """
    Resolve a ``module.attr`` path to the kernel callable.

    Resolution happens once, at factory-build time, so a mistyped path is
    a configuration error the server reports at startup rather than a
    runtime failure that would fail every call closed.

    :param path: Dotted path, e.g.
        ``"omnigent.orchestration.council_roster.evaluate_peer_membership"``.
    :param name: The declaration's name, for the error message.
    :returns: The resolved callable.
    :raises ValueError: If the path has no module part, cannot be
        imported, has no such attribute, or is not callable.
    """
    module_path, _, attr = path.rpartition(".")
    if not module_path:
        raise ValueError(
            f"governance kernel {name!r}: path {path!r} must be a dotted "
            f"'module.attribute' reference",
        )
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ValueError(
            f"governance kernel {name!r}: cannot import {module_path!r} ({exc})",
        ) from exc
    try:
        target = getattr(module, attr)
    except AttributeError as exc:
        raise ValueError(
            f"governance kernel {name!r}: {module_path!r} has no attribute {attr!r}",
        ) from exc
    if not callable(target):
        raise ValueError(
            f"governance kernel {name!r}: {path!r} resolved to a "
            f"{type(target).__name__}, which is not callable",
        )
    return target


def _binding_from(entry: object, *, index: int) -> KernelBinding:
    """
    Build one :class:`KernelBinding` from a declaration entry.

    Unknown keys are rejected rather than ignored: a typo in a gate's
    declaration would otherwise quietly disable the part it misspells.

    :param entry: One item of the ``kernels`` argument.
    :param index: Position in the list, for the error message.
    :returns: The validated binding.
    :raises ValueError: On any malformed field.
    """
    if not isinstance(entry, Mapping):
        raise ValueError(
            f"governance kernel #{index}: expected a mapping, got {type(entry).__name__}",
        )
    unknown = sorted(set(entry) - _KERNEL_KEYS)
    if unknown:
        raise ValueError(
            f"governance kernel #{index}: unknown key(s) {unknown}; "
            f"expected {sorted(_KERNEL_KEYS)}",
        )
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError(f"governance kernel #{index}: 'name' must be a non-empty string")
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError(f"governance kernel {name!r}: 'path' must be a non-empty string")

    raw_inputs = entry.get("inputs") or {}
    if not isinstance(raw_inputs, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_inputs.items()
    ):
        raise ValueError(
            f"governance kernel {name!r}: 'inputs' must map argument names to dotted event paths",
        )

    raw_constants = entry.get("constants") or {}
    if not isinstance(raw_constants, Mapping) or not all(
        isinstance(k, str) for k in raw_constants
    ):
        raise ValueError(
            f"governance kernel {name!r}: 'constants' must map argument names to values",
        )

    raw_severities = entry.get("severity_by_outcome") or {}
    if not isinstance(raw_severities, Mapping) or not raw_severities:
        raise ValueError(
            f"governance kernel {name!r}: 'severity_by_outcome' must map at least "
            f"one kernel outcome to a severity",
        )

    raw_tools = entry.get("applies_to_tools") or ()
    if isinstance(raw_tools, str) or not isinstance(raw_tools, Sequence):
        raise ValueError(
            f"governance kernel {name!r}: 'applies_to_tools' must be a list of tool names",
        )
    if not all(isinstance(tool, str) for tool in raw_tools):
        raise ValueError(
            f"governance kernel {name!r}: 'applies_to_tools' must contain only strings",
        )

    # KernelBinding validates the severity vocabulary itself; surface its
    # message under this declaration's name.
    try:
        return KernelBinding(
            name=name,
            kernel=_resolve_kernel(path, name=name),
            inputs=dict(raw_inputs),
            constants=dict(raw_constants),
            severity_by_outcome=dict(raw_severities),
            applies_to_tools=tuple(raw_tools),
        )
    except ValueError as exc:
        raise ValueError(f"governance kernel {name!r}: {exc}") from exc


# ── Factory ───────────────────────────────────────────────────────────────────


def governance_kernels_policy(
    *,
    kernels: Sequence[object],
    ask_at: str | None = "ELEVATED",
    deny_at: str | None = "CRITICAL",
    unassessed_action: str = ACTION_ALLOW,
    report_only: bool = True,
    state_key: str = DEFAULT_GOVERNANCE_STATE_KEY,
    event_types: Sequence[str] = _DEFAULT_EVENT_TYPES,
    reason: str = "Governance kernel assessment",
) -> Any:  # type: ignore[explicit-any]
    """
    Build the evaluator that runs declared governance kernels.

    :param kernels: Kernel declarations — see the module docstring.
    :param ask_at: Severity at or above which the verdict is ``ASK``;
        ``None`` disables asking.
    :param deny_at: Severity at or above which the verdict is ``DENY``;
        ``None`` disables denying.
    :param unassessed_action: Verdict when a kernel could not be
        evaluated. Defaults to ``ALLOW`` so an attachment never changes
        behaviour before its inputs are wired.
    :param report_only: When true (the default) the verdict is always
        ``ALLOW`` while the full assessment is still recorded — the safe
        way to watch a tightening before it bites.
    :param state_key: ``session_state`` key holding the assessment.
    :param event_types: Event types to judge; others abstain untouched.
    :param reason: Human-readable prefix on ``ASK`` / ``DENY``.
    :returns: The policy evaluator callable.
    :raises ValueError: On any malformed declaration, so a broken gate is
        reported when the spec is loaded rather than at the first call.
    """
    if not kernels:
        raise ValueError(
            "governance_kernels_policy needs at least one kernel declaration",
        )
    bindings: list[KernelBinding] = []
    seen: set[str] = set()
    for index, entry in enumerate(kernels):
        binding = _binding_from(entry, index=index)
        if binding.name in seen:
            raise ValueError(
                f"governance kernel {binding.name!r} is declared more than once; "
                f"names qualify reason codes and must be unique",
            )
        seen.add(binding.name)
        bindings.append(binding)

    profile = GateProfile(
        ask_at=ask_at,
        deny_at=deny_at,
        unassessed_action=cast("GateAction", unassessed_action),
        report_only=report_only,
    )
    enforcing = replace(profile, report_only=False)
    judged_types = tuple(event_types)

    def _evaluate(event: PolicyEvent) -> PolicyResponse:
        if event.get("type") not in judged_types:
            return _ALLOW

        assessment = evaluate_bindings(bindings, cast("Mapping[str, object]", event))
        action = profile.action_for(assessment)
        assessed_action = enforcing.action_for(assessment)
        missing = {
            verdict.kernel: list(verdict.missing_inputs)
            for verdict in assessment.verdicts
            if verdict.missing_inputs
        }
        update: StateUpdateEntry = {
            "key": state_key,
            "action": "set",
            "value": {
                "severity": assessment.severity,
                "action": action,
                "assessed_action": assessed_action,
                "report_only": report_only,
                "reason_codes": list(assessment.reason_codes),
                "unassessed": list(assessment.unassessed),
                "missing_inputs": missing,
            },
        }
        response: PolicyResponse = {"result": action, "state_updates": [update]}
        if action != ACTION_ALLOW:
            codes = ", ".join(assessment.reason_codes) or "no reason codes reported"
            response["reason"] = f"{reason} [{assessment.severity}]: {codes}"
        return response

    return _evaluate


# ── Registry ──────────────────────────────────────────────────────────────────

_SEVERITY_ENUM = ["CLEAR", "NOTICE", "ELEVATED", "CRITICAL"]

POLICY_REGISTRY = [
    {
        "handler": "omnigent.policies.builtins.governance_kernels.governance_kernels_policy",
        "kind": "factory",
        "name": "Governance Kernel Gate",
        "description": (
            "Runs declared omnigent.orchestration decision kernels against the live "
            "event and turns their outcomes into ALLOW / ASK / DENY."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "kernels": {
                    "type": "array",
                    "description": "Kernel attachments to evaluate, in order.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "Identifier qualifying this kernel's "
                                'reason codes (e.g. "council_roster").',
                            },
                            "path": {
                                "type": "string",
                                "description": "Dotted path to the kernel callable "
                                "(e.g. omnigent.orchestration.council_roster."
                                "evaluate_peer_membership).",
                            },
                            "inputs": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Kernel argument -> dotted event path "
                                '(e.g. {"caller_labels": "context.labels"}).',
                            },
                            "constants": {
                                "type": "object",
                                "description": "Kernel arguments the event never "
                                "carries because they are settings, not facts "
                                '(e.g. {"monologue_threshold": 3}).',
                            },
                            "severity_by_outcome": {
                                "type": "object",
                                "additionalProperties": {
                                    "type": "string",
                                    "enum": _SEVERITY_ENUM,
                                },
                                "description": "Kernel outcome -> severity. An outcome "
                                "left unmapped is treated as CRITICAL.",
                            },
                            "applies_to_tools": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Tools this kernel judges; empty means "
                                "every tool call.",
                            },
                        },
                        "required": ["name", "path", "severity_by_outcome"],
                    },
                },
                "ask_at": {
                    "type": "string",
                    "enum": _SEVERITY_ENUM,
                    "description": "Severity at or above which the verdict is ASK.",
                    "default": "ELEVATED",
                },
                "deny_at": {
                    "type": "string",
                    "enum": _SEVERITY_ENUM,
                    "description": "Severity at or above which the verdict is DENY.",
                    "default": "CRITICAL",
                },
                "unassessed_action": {
                    "type": "string",
                    "enum": ["ALLOW", "ASK", "DENY"],
                    "description": "Verdict when a kernel's inputs are not present in the event.",
                    "default": "ALLOW",
                },
                "report_only": {
                    "type": "boolean",
                    "description": "Record the assessment but always return ALLOW.",
                    "default": True,
                },
                "state_key": {
                    "type": "string",
                    "description": "session_state key holding the latest assessment.",
                    "default": DEFAULT_GOVERNANCE_STATE_KEY,
                },
                "event_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Event types to judge (default: tool_call).",
                },
                "reason": {
                    "type": "string",
                    "description": "Human-readable prefix on ASK / DENY verdicts.",
                },
            },
            "required": ["kernels"],
        },
    },
]
