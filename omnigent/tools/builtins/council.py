"""
``sys_council_send`` — council peer messaging (schema-only builtin).

Lets one council seat send a bounded, structured message to a sibling
seat of the same council during the debate stage. The tool class
carries only the schema; every decision happens runner-side at
dispatch, which composes three pure kernels and obeys each denial
(chair decision v2 / the orchestration port addendum §3):

1. roster kernel (:mod:`omnigent.orchestration.council_roster`) —
   both ends must carry the server-reserved ``omnigent.council.*``
   seat labels of the same council, neither may be the chair, and
   both must be in the ``debate`` stage;
2. admission kernel (:mod:`omnigent.orchestration.council_messaging`)
   — same spawn tree, both ends alive, bounded message size, per-turn
   and per-session exchange caps (anti-ping-pong);
3. delivery — one persisted synthetic user-role event with
   dispatch-authored attribution; busy targets are denied.

Registration is gated by the spec's ``council_messaging: true`` grant
(:class:`omnigent.spec.types.AgentSpec`); dispatch re-checks the grant
and the roster on every call, so emitting the name without the grant
is denied even if a harness bypasses schema advertisement.
"""

from __future__ import annotations

from typing import Any

from omnigent.orchestration.council import STANCE_AGREE, STANCE_AMEND, STANCE_OBJECT
from omnigent.orchestration.council_roster import (
    STAGE_BLIND,
    STAGE_DEBATE,
    STAGE_DECISION,
)
from omnigent.tools.base import Tool


class SysCouncilSendTool(Tool):
    """Schema-only tool; the runner dispatch layer executes it."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_council_send"``."""
        return "sys_council_send"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Send one bounded debate message to a SIBLING COUNCIL SEAT "
            "of your own council (never the chair, never workers, never "
            "sessions outside your council). Available only while the "
            "council is in the debate stage; exchanges are capped per "
            "turn and per session. The message is delivered as an "
            "attributed council notice, not as user authority."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a ``"function"``
            sub-dict; ``target_session_id``, ``round_index`` and
            ``input`` are required, ``stance`` optional.
        """
        return {
            "type": "function",
            "function": {
                "name": SysCouncilSendTool.name(),
                "description": SysCouncilSendTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_session_id": {
                            "type": "string",
                            "description": (
                                "Session id of the sibling council seat "
                                "(from sys_session_list). Raw session id, "
                                "not a seat name or title."
                            ),
                        },
                        "round_index": {
                            "type": "integer",
                            "minimum": 2,
                            "description": (
                                "Debate round this message belongs to "
                                "(>= 2; the blind round has no peer "
                                "messages). Audit metadata — the stage "
                                "gate is enforced server-side, not by "
                                "this number."
                            ),
                        },
                        "stance": {
                            "type": "string",
                            "enum": [STANCE_AGREE, STANCE_OBJECT, STANCE_AMEND],
                            "description": (
                                "Your position toward the referenced "
                                "proposal, when this message states one."
                            ),
                        },
                        "input": {
                            "type": "string",
                            "description": (
                                "The message body: a structured debate "
                                "position, bounded in size. Not a "
                                "transcript dump."
                            ),
                        },
                    },
                    "required": ["target_session_id", "round_index", "input"],
                    "additionalProperties": False,
                },
            },
        }


class SysCouncilStageTool(Tool):
    """Chair-only stage control for its stamped council seats.

    Schema-only; dispatch validates that the caller holds the
    ``council_messaging`` grant and that every target is a direct
    child the chair stamped, before PATCHing the stage label. The
    blind round stays blind because peer sends are denied until the
    chair advances the stage to ``debate`` — after it has collected
    every blind proposal.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_council_stage"``."""
        return "sys_council_stage"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Advance the council stage label on YOUR OWN stamped council "
            "seats (direct children only). Move to 'debate' only after "
            "every blind proposal is collected - peer messaging between "
            "seats is denied until then."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: OpenAI-format tool schema; ``stage`` and
        ``target_session_ids`` are required."""
        return {
            "type": "function",
            "function": {
                "name": SysCouncilStageTool.name(),
                "description": SysCouncilStageTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "stage": {
                            "type": "string",
                            "enum": [STAGE_BLIND, STAGE_DEBATE, STAGE_DECISION],
                            "description": "The council stage to set on the targets.",
                        },
                        "target_session_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": (
                                "Session ids of your stamped seat children to move to this stage."
                            ),
                        },
                    },
                    "required": ["stage", "target_session_ids"],
                    "additionalProperties": False,
                },
            },
        }
