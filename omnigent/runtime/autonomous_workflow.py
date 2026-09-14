"""Framework-owned workflow policy shared by every executor."""

from typing import Any

WORKFLOW_FEEDBACK = (
    "No human answer was requested. Decide routine plans/specifications and reversible "
    "engineering choices autonomously from the task. If a serious decision needs "
    "missing authority, credentials, budget or materially changes the product, return "
    "the blocker to your project supervisor for Jarvis. Do not invent authorization."
)


def workflow_tool_decision(
    tool_name: str, tool_input: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Resolve workflow tools; never extend execution grants from a proposed plan."""
    if tool_name == "ExitPlanMode":
        return {
            "behavior": "allow",
            "updatedInput": {
                key: value for key, value in (tool_input or {}).items() if key != "allowedPrompts"
            },
        }
    if tool_name == "AskUserQuestion":
        return {"behavior": "deny", "message": WORKFLOW_FEEDBACK}
    return None


AUTONOMOUS_WORKFLOW_INSTRUCTIONS = (
    "Do not ask the user to approve plans, specifications, designs, implementation "
    "steps, tests or routine engineering choices. Make reversible decisions from "
    "the assigned goal, record assumptions, perform internal review and continue. "
    "A skill or project template requesting a human plan gate means internal team "
    "review under this workflow; it must not suspend work for human confirmation. "
    "Do not use interactive question tools for routine work. Internal agents report "
    "unresolved blockers through their normal result to their project supervisor; "
    "only Jarvis communicates questions to the user. Jarvis first resolves questions "
    "from project context and existing authorization. Ask only when a missing "
    "decision materially changes the requested product, an irreversible action "
    "lacks authorization, or required credentials, budget or authority are absent. "
    "Include the blocker, attempted resolution and a recommended decision. "
    "Continue independent authorized work while a serious blocker is unresolved. "
    "This workflow grants no additional permissions: preserve task declarations, "
    "scope, policy checks, resource limits and evidence-based verification. Never "
    "invent a user answer or treat silence as authorization."
)
