"""Built-in *tool-result provenance recorder* policy.

Attaches at the ``TOOL_RESULT`` phase and writes one record per observed
tool output into the conversation's ledger
(:mod:`omnigent.provenance`), so a reviewer can later ask whether a tool
result sitting in a transcript was ever actually observed leaving a tool.

**This is a recorder, not a gate.** It always returns ALLOW. Nothing is
blocked, no approval is requested, and the observed output is never
altered — attaching it cannot change what an agent is allowed to do. The
verdict-shaped half (refusing to accept an unprovenanced result during
review) is deliberately a separate concern: a control that both records
and blocks would have to be trusted twice before it could be trusted
once.

Coverage, stated precisely
--------------------------

This recorder sees exactly what the ``TOOL_RESULT`` phase sees, and that
is less than the whole platform. Measured against the tree on
2026-09-01, the phase runs at four places and no others:

- **MCP tools** proxied by the server's ``tools/call`` path
  (``omnigent/server/routes/_sessions/orchestration.py``);
- **native harnesses**, via the relay hook mapping ``PostToolUse`` to
  ``PHASE_TOOL_RESULT``
  (:func:`omnigent.native_policy_hook.hook_payload_to_evaluation_request`);
- the **goose** and **qwen** in-process executors, which call the
  evaluation themselves;
- **delayed sub-agent output** (``sys_session_send``), posted from
  ``omnigent/runner/tool_dispatch.py``.

Not covered: a **locally dispatched builtin tool** on an in-process
harness — ``sys_os_shell``, ``sys_os_write``, ``web_fetch`` and the rest.
The gate that would evaluate them,
:meth:`omnigent.runner.policy.RunnerToolPolicyGate.evaluate_tool_result`,
is complete and has no caller anywhere in ``omnigent/``; the runner
builds the gate and invokes only ``evaluate_tool_call``. That hole is
recorded in ``dev/lint/orphan_policy_seams_baseline.txt`` and guarded by
``dev/lint/lint_no_orphan_policy_seams.py``. Until it is wired, a
conversation on an in-process harness can hold shell output this policy
never saw — and verification will say ``UNPROVENANCED``, which is the
honest answer to "was this observed?" and the wrong answer to "was this
fabricated?". Read a finding against such a session accordingly.

A second boundary, for the harnesses that *are* covered: for a native
harness the record proves *the platform observed this output at a point
the model cannot write to*, not *the platform executed it*. The vendor
CLI did the execution.

Nor does a record mean the underlying command was honest — a shimmed
binary on ``PATH`` produces a real execution of a lying program, and this
policy records it faithfully. What the ledger removes is the cheaper
attack: output that never came from any execution at all.

Self-selection is a contract, not a nicety
------------------------------------------

``type: function`` policies do not get to declare their phases: the spec
parser ignores ``on:`` for them and stores ``on=None``
(:func:`omnigent.spec.parser._parse_policy_base_fields`), so the engine
offers this callable *every* phase and the callable is responsible for
abstaining on the ones it does not handle. Writing ``on: [tool_result]``
in YAML looks like it scopes the policy and does nothing at all — hence
its absence from the example below, and hence the abstain-first branch in
:func:`tool_result_provenance_recorder`.

YAML usage (under ``guardrails:``, which is where the parser reads
``policies`` from)::

    guardrails:
      policies:
        tool_provenance:
          type: function
          function:
            path: omnigent.policies.builtins.tool_provenance.tool_result_provenance_recorder
            arguments:
              max_records: 1000
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from omnigent.policies.schema import PolicyEvent, PolicyResponse, StateUpdateEntry
from omnigent.provenance.ledger import (
    DEFAULT_MAX_RECORDS,
    ERRORS_KEY,
    state_updates_for_record,
)
from omnigent.provenance.records import ToolResultRecord

_log = logging.getLogger(__name__)

# Dotted path stamped into the ledger attestation, so a reviewer reading
# a conversation row can tell which recorder opened it.
RECORDER_HANDLER = "omnigent.policies.builtins.tool_provenance.tool_result_provenance_recorder"

_ALLOW: PolicyResponse = {"result": "ALLOW"}


@dataclass(frozen=True)
class _RecorderCfg:
    """
    Resolved recorder configuration.

    :param max_records: Cap on stored records per conversation.
    :param record_tools: Canonical tool names to record, empty meaning
        "every tool".
    :param skip_tools: Canonical tool names never recorded.
    :param record_unnamed: Whether to record results whose tool name the
        enforcement site could not resolve.
    """

    max_records: int
    record_tools: frozenset[str]
    skip_tools: frozenset[str]
    record_unnamed: bool


def _matches(tool: str, names: frozenset[str]) -> bool:
    """
    Test *tool* against a configured name set, MCP-prefix-agnostically.

    A configured ``"fetch"`` matches the raw event tool ``"fetch"``,
    ``"mcp__web__fetch"`` and ``"web__fetch"`` alike — the same matching
    rule the built-in risk-score policy uses, so operators do not have to
    know which server prefix a tool arrived under.

    :param tool: Raw tool name from the event, e.g. ``"mcp__web__fetch"``.
    :param names: Configured canonical names.
    :returns: Whether *tool* is in the set.
    """
    if tool in names:
        return True
    return any(tool.endswith(f"__{name}") for name in names)


def _should_record(tool: str | None, cfg: _RecorderCfg) -> bool:
    """
    Decide whether this result is in scope for recording.

    :param tool: Resolved tool name, or ``None``.
    :param cfg: Resolved configuration.
    :returns: Whether to write a record.
    """
    if tool is None:
        return cfg.record_unnamed
    if cfg.skip_tools and _matches(tool, cfg.skip_tools):
        return False
    if cfg.record_tools:
        return _matches(tool, cfg.record_tools)
    return True


def _call_id(event: PolicyEvent) -> str | None:
    """
    Best-effort extraction of the originating call id.

    Usually absent: on ``TOOL_RESULT`` the event's ``data`` is
    ``{"result": …}`` and ``request_data`` is the tool-call payload
    (``name`` + ``arguments``), neither of which is required to carry the
    id. The record stores ``None`` rather than inventing a correlation
    key — verification matches on the output digest, not on the id.

    :param event: The ``tool_result`` policy event.
    :returns: The call id, or ``None``.
    """
    for source in (event.get("data"), event.get("request_data")):
        if isinstance(source, dict):
            candidate = source.get("call_id")
            if isinstance(candidate, str) and candidate:
                return candidate
    return None


def _context_field(event: PolicyEvent, key: str) -> str | None:
    """
    Read one string field out of the event's ``context``.

    :param event: The policy event.
    :param key: Field name, e.g. ``"harness"``.
    :returns: The value, or ``None`` when absent or not a string.
    """
    context = event.get("context")
    if not isinstance(context, dict):
        return None
    value = context.get(key)
    return value if isinstance(value, str) else None


def _payload(event: PolicyEvent) -> object:
    """
    Extract the observed tool output from the event.

    :param event: The ``tool_result`` policy event, whose ``data`` is
        ``{"result": <tool-output>}``.
    :returns: The result payload. Falls back to ``data`` itself when the
        expected wrapper is missing, so a shape change degrades to
        "recorded something" rather than "recorded nothing".
    """
    data = event.get("data")
    if isinstance(data, dict) and "result" in data:
        return data["result"]
    return data


def tool_result_provenance_recorder(
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
    record_tools: list[str] | None = None,
    skip_tools: list[str] | None = None,
    record_unnamed: bool = True,
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build the tool-result provenance recorder callable.

    :param max_records: Cap on records stored per conversation. Reaching
        it drops the oldest records and counts them, which turns a later
        miss into "undecidable" rather than "unprovenanced". Defaults to
        ``1000`` (roughly 110 KB of pre-compression JSON).
    :param record_tools: When set, record only these tools, e.g.
        ``["sys_os_shell", "fetch"]``. ``None`` records every tool —
        the right default, because a hole is created by whichever tool
        was left out.
    :param skip_tools: Tools never recorded, e.g. ``["sys_read_inbox"]``.
        Applied before ``record_tools``.
    :param record_unnamed: Whether to record a result whose tool name the
        enforcement site could not resolve. Defaults to ``True``: an
        unnamed execution is exactly the kind a reviewer most wants
        accounted for.
    :returns: A one-argument policy callable that always ALLOWs.
    :raises ValueError: If ``max_records`` is below 1 — a zero cap would
        record nothing while the attestation claimed a live recorder.
    """
    if max_records < 1:
        raise ValueError(
            f"tool_result_provenance_recorder: max_records must be >= 1, got {max_records}",
        )
    cfg = _RecorderCfg(
        max_records=max_records,
        record_tools=frozenset(record_tools or []),
        skip_tools=frozenset(skip_tools or []),
        record_unnamed=record_unnamed,
    )

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        """
        Record one observed tool result; never block.

        :param event: The policy event.
        :returns: ALLOW carrying the ledger's state updates, or ``None``
            to abstain on any phase other than ``tool_result``.
        """
        if event.get("type") != "tool_result":
            return None

        tool = event.get("target")
        tool_name = tool if isinstance(tool, str) and tool else None
        if not _should_record(tool_name, cfg):
            return None

        try:
            record = ToolResultRecord.observe(
                payload=_payload(event),
                tool=tool_name,
                call_id=_call_id(event),
                harness=_context_field(event, "harness"),
                model=_context_field(event, "model"),
            )
            updates: list[StateUpdateEntry] = state_updates_for_record(
                record,
                event.get("session_state"),
                recorder=RECORDER_HANDLER,
                max_records=cfg.max_records,
            )
        except Exception:  # noqa: BLE001 — a recorder must never break the turn it observes
            # The engine turns a raised exception into a fail-closed DENY,
            # which for a recorder would block a result that already
            # executed. Absorb it, but count it: ``read_ledger`` reads this
            # key, and any non-zero value downgrades a later miss from
            # "fabricated" to "cannot tell" — a recorder that silently
            # stopped would otherwise turn its own outage into findings
            # against honest outputs.
            _log.exception("tool_provenance: failed to record a tool result")
            return {
                "result": "ALLOW",
                "state_updates": [{"key": ERRORS_KEY, "action": "increment", "value": 1}],
            }

        return {"result": "ALLOW", "state_updates": updates}

    return _evaluate


# ── Registry ──────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": RECORDER_HANDLER,
        "kind": "factory",
        "name": "Tool-Result Provenance Recorder",
        "description": (
            "Records one execution-provenance entry per observed tool result into "
            "the conversation's session_state ledger (digest only, never the "
            "output text), so a reviewer can tell a real tool result from text "
            "authored inside the conversation. Always ALLOW — it records, it "
            "never gates. Verify with `python -m omnigent.provenance verify`."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "max_records": {
                    "type": "integer",
                    "description": (
                        "Cap on records stored per conversation. Reaching it drops the "
                        "oldest records and counts them, so a later miss reports as "
                        "undecidable rather than unprovenanced."
                    ),
                    "default": DEFAULT_MAX_RECORDS,
                },
                "record_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "When set, record only these tools (MCP-prefix-agnostic, e.g. "
                        '["sys_os_shell"]). Omit to record every tool.'
                    ),
                },
                "skip_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        'Tools never recorded (e.g. ["sys_read_inbox"]). Applied before '
                        "record_tools."
                    ),
                },
                "record_unnamed": {
                    "type": "boolean",
                    "description": (
                        "Record results whose tool name the enforcement site could not "
                        "resolve. Defaults to true — an unnamed execution is the kind a "
                        "reviewer most wants accounted for."
                    ),
                    "default": True,
                },
            },
        },
    },
]
