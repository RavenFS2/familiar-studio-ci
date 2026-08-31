"""Emergency-stop lifecycle tools."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool


class SysEmergencyStopTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_emergency_stop"

    @classmethod
    def description(cls) -> str:
        return "Immediately latch and stop the current session's complete child-session tree."

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        }


class SysEmergencyRestartTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_emergency_restart"

    @classmethod
    def description(cls) -> str:
        return "Re-enable the current stopped session tree with explicit confirmation."

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {"confirmed": {"type": "boolean"}},
                    "required": ["confirmed"],
                    "additionalProperties": False,
                },
            },
        }
