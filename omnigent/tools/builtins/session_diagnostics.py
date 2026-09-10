"""Read-only diagnostics for a native transcript exported into the workspace."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from omnigent.research.transcript_stats import drift_check, parse_session_file
from omnigent.research.usage_blocks import assemble_blocks, block_projection, collect_usage_events
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments
from omnigent.tools.builtins.artifact_manifest import _resolve

_MAX_BYTES = 8 * 1024 * 1024


class SessionDiagnosticsTool(Tool):
    """Analyze an explicitly selected Claude JSONL export without exposing messages."""

    @classmethod
    def name(cls) -> str:
        return "session_diagnostics"

    @classmethod
    def description(cls) -> str:
        return (
            "Diagnose a Claude Code JSONL transcript exported inside this workspace: "
            "tool/API failures, observed write-scope drift, token usage and estimated "
            "five-hour usage blocks. Read-only; returns no message text. Other formats "
            "and unavailable exports are reported explicitly. Usage projections are "
            "observations of this file, not account quota or permission to retry."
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
                        "transcript": {
                            "type": "string",
                            "description": "Workspace-relative JSONL export.",
                        },
                        "declared_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Declared paths using the transcript's path notation.",
                        },
                    },
                    "required": ["transcript"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        try:
            args, error = parse_json_object_arguments(arguments)
            if args is None:
                raise ValueError(error)
            if ctx.workspace is None:
                raise ValueError("workspace binding unavailable")
            name = args.get("transcript")
            declared = args.get("declared_paths", [])
            if not isinstance(name, str) or not name.strip():
                raise ValueError("transcript must be a workspace-relative JSONL path")
            if (
                not isinstance(declared, list)
                or len(declared) > 256
                or any(not isinstance(p, str) or len(p) > 2048 for p in declared)
            ):
                raise ValueError("declared_paths must contain at most 256 path strings")
            source = _resolve(name, ctx.workspace)
            if source.suffix.lower() != ".jsonl" or not source.is_file():
                raise ValueError("selected JSONL transcript is unavailable")
            if source.stat().st_size > _MAX_BYTES:
                raise ValueError("transcript exceeds 8 MiB; provide a bounded export")
            stats = parse_session_file(source)
            if not (
                stats.user_turns
                or stats.assistant_messages
                or stats.tool_calls
                or stats.api_errors
            ):
                raise ValueError("no supported Claude Code transcript records found")
            blocks = assemble_blocks(collect_usage_events(source))
            now = datetime.now(timezone.utc)
            result = {
                "status": "ok",
                "format": "claude-code-jsonl",
                "scope": "selected-file-only",
                "stats": stats.to_dict(),
                "drift": drift_check(declared, stats.files_touched).to_dict(),
                "usage_blocks": [
                    {**b.to_dict(), "projection": block_projection(b, now=now)} for b in blocks
                ],
                "quota_remaining": None,
            }
            return json.dumps(result)
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            return json.dumps({"status": "unavailable", "reason": str(exc)})
