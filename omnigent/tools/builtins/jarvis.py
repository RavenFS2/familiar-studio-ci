"""Session-bound control of the user's persistent platform manager."""

from typing import Any

from omnigent.tools.base import Tool


class JarvisManageTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "jarvis_manage"

    @classmethod
    def description(cls) -> str:
        return (
            "Manage your Jarvis portfolio and durable memory. status reads current state; "
            "create_project launches an independent council project (title, message, workspace, "
            "optional host_id); read_project reads evidence (session_id); send steers a linked "
            "project (session_id, message); remember stores concise memory in payload.text; "
            "track/untrack links or unlinks a project (session_id); acknowledge records "
            "handling an event (event_id); pause/resume controls observation. "
            "Command replies are compact; use status/read_project to inspect updated evidence. "
            "Large reads return JSON text pages: repeat the same read action with next_payload "
            "until null, then concatenate response_page values and parse JSON. "
            "response_path selects object keys (e.g. ['project','evidence']); "
            "response_changed means restart the read, never mix revisions. "
            "For send, ok is true only for outcome=delivered, meaning server input acceptance, "
            "not verified project execution or completion. offline/deferred/uncertain are not "
            "delivery confirmation. Server enforces owner access. "
            "An uncertain launch must be reconciled, not repeated."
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
                        "action": {
                            "type": "string",
                            "enum": [
                                "status",
                                "create_project",
                                "read_project",
                                "send",
                                "remember",
                                "track",
                                "untrack",
                                "acknowledge",
                                "pause",
                                "resume",
                            ],
                        },
                        "payload": {
                            "type": "object",
                            "description": (
                                "Arguments for the selected action. status, pause and resume "
                                "may omit payload or use {}. remember uses payload.text."
                            ),
                            "properties": {
                                "response_path": {
                                    "type": "array",
                                    "items": {"type": "string", "maxLength": 128},
                                    "maxItems": 16,
                                    "description": (
                                        "Read-only selection of nested object keys "
                                        "for status/read_project."
                                    ),
                                },
                                "response_offset": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "description": (
                                        "Read-only character offset from next_payload."
                                    ),
                                },
                                "response_sha256": {
                                    "type": "string",
                                    "pattern": "^[0-9a-f]{64}$",
                                    "description": (
                                        "Read-only continuation content digest from next_payload."
                                    ),
                                },
                                "text": {
                                    "type": "string",
                                    "description": (
                                        "Required for remember: concise durable preference or "
                                        "verified finding to store as memory."
                                    ),
                                },
                                "session_id": {
                                    "type": "string",
                                    "description": (
                                        "Required for read_project, send, track and untrack: "
                                        "the target project's session ID."
                                    ),
                                },
                                "event_id": {
                                    "type": "string",
                                    "description": "Required for acknowledge: the event ID.",
                                },
                                "title": {
                                    "type": "string",
                                    "description": "Required for create_project: project title.",
                                },
                                "message": {
                                    "type": "string",
                                    "description": (
                                        "Required for create_project: goal, acceptance criteria "
                                        "and constraints. Required for send: project guidance."
                                    ),
                                },
                                "workspace": {
                                    "type": "string",
                                    "description": (
                                        "Required for create_project: absolute workspace path "
                                        "on the selected host."
                                    ),
                                },
                                "host_id": {
                                    "type": "string",
                                    "description": (
                                        "Optional for create_project: target host ID; "
                                        "omission uses the Jarvis profile's host."
                                    ),
                                },
                            },
                            "additionalProperties": True,
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
