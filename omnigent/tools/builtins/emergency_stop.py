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
        return (
            "Emergency-stop at an explicit scope. Default scope 'subtree' latches and stops "
            "this session and its descendants; 'session' stops only this session; 'turn' "
            "interrupts the current turn without latching; 'root-tree' stops the whole "
            "tree from the real root and requires confirmed=true. dry_run previews the "
            "blast radius (planned session ids) without stopping anything."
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
                        "scope": {
                            "type": "string",
                            "enum": ["turn", "session", "subtree", "root-tree"],
                            "description": "What to stop; default 'subtree'.",
                        },
                        "confirmed": {
                            "type": "boolean",
                            "description": "Required for scope 'root-tree' from a child session.",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "Preview the planned sessions without stopping.",
                        },
                    },
                    "additionalProperties": False,
                },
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
