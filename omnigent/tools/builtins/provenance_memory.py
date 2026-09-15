"""Persistent fact memory through the transaction-safe Lemmalog gateway."""

from __future__ import annotations

import json
from typing import Any

from omnigent.runtime.lemmalog_gateway import execute_provenance_memory
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments


class ProvenanceMemoryTool(Tool):
    """Both native runner dispatch and ToolManager execute the same gateway."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        del config

    @classmethod
    def name(cls) -> str:
        return "provenance_memory"

    @classmethod
    def description(cls) -> str:
        return (
            "Store and query task facts with source references in this workspace. "
            "Use context to retrieve memory, observe to assert facts (Alice --works_at--> Acme), "
            'query with current("Alice", "works_at", X), why for proof, retract to correct '
            "facts, install_rules for Datalog derivations. Mutations require source. "
            "References are caller claims, not independently verified evidence. "
            "Unavailable engine is reported explicitly; status checks the actual engine."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": [
                                "status",
                                "context",
                                "observe",
                                "query",
                                "why",
                                "retract",
                                "install_rules",
                            ],
                        },
                        "text": {"type": "string", "maxLength": 16000},
                        "source": {"type": "string", "maxLength": 2048},
                        "budget_tokens": {"type": "integer", "minimum": 50, "maximum": 4000},
                    },
                    "required": ["operation"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        if ctx.workspace is None or not ctx.conversation_id:
            return json.dumps({"status": "unavailable", "reason": "workspace_or_session_missing"})
        parsed, error = parse_json_object_arguments(arguments)
        if error or parsed is None:
            return json.dumps({"status": "error", "reason": error})
        return json.dumps(
            execute_provenance_memory(
                parsed,
                workspace=ctx.workspace,
                session_id=ctx.conversation_id,
            )
        )
