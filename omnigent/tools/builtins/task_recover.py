"""Schema for the runner-owned, non-replaying recovery consumer."""

from typing import Any

from omnigent.tools.base import Tool


class TaskRecoverTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "task_recover"

    @classmethod
    def description(cls) -> str:
        return (
            "Recover an interrupted ready artifact task in this session by rechecking its file. "
            "Never runs shell commands or repeats the work. Closes only on a fresh passing "
            "platform observation; unknown/command/missing artifacts require attention. "
            "Use task_list to find open tasks after resuming a session."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
            },
        }
