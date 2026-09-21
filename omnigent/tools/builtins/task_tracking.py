"""Built-in tools: declare, verify and close durable tasks (FS-TASK-TOOLS-02).

FS-TASK-ENTITY-01 gave the platform a task that carries a checkable
definition of done and closes with a verdict, reachable over
``/v1/tasks``. That left the loop open on the agents themselves: an agent
running a turn could not declare what it was doing, record what it
checked, or close the work. These four schema-only tools are that
entrance, dispatched by the ``_TASK_TRACKING_TOOLS`` branch in
:mod:`omnigent.runner.tool_dispatch`, which calls the same REST routes —
the runner is a separate process and holds no store.

The lifecycle gate is not re-implemented here or in the dispatch branch.
Every refusal (no usable acceptance criterion, no passing check on the
running attempt, a closed task, a spent attempt budget) comes back from
the server as the tool's own result, because the refusal is what the
agent needs to read.

**An agent cannot vouch for itself.** ``task_check`` records its outcome
at the ``agent_reported`` provenance tier, and the tier is set by the
dispatch branch rather than taken from the arguments — there is no
argument for it. So a ``manual`` acceptance criterion (which the server
closes only on a ``human_attested`` check) cannot be closed by an agent
at all, and a machine-checkable one closes with a permanent record that
the evidence was the agent's word. That distinction is what keeps a
completion number from quietly becoming a self-assessment.
"""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

# Kept in step with omnigent.orchestration.task_acceptance; duplicated as
# literals because a tool schema is data sent to a model, not an import
# the runner resolves at call time.
_ACCEPTANCE_KINDS = ["command", "artifact", "judge", "manual", "deployment"]
_TERMINAL_STATES = ["succeeded", "failed", "abandoned"]
_WAITING_STATES = ["waiting_external", "waiting_approval"]
_STATES = ["draft", "ready", "running", *_WAITING_STATES, *_TERMINAL_STATES]
_CHECK_OUTCOMES = ["passed", "failed", "not_evaluated", "blocked"]

_ACCEPTANCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": ("How this task will be proven done. Declared before the work, not after."),
    "properties": {
        "kind": {
            "type": "string",
            "enum": _ACCEPTANCE_KINDS,
            "description": (
                "command: a command whose exit code decides. artifact: a file "
                "that must exist and optionally match a digest. judge: another "
                "agent answering a stated question with a required verdict. "
                "manual: a person decides — honest, but then only a human can "
                "close the task. deployment: a deploy proven as one "
                "transaction — the declared revision is really running, the "
                "container is healthy, the external route answers and a smoke "
                "passes, with a rollback when any of it fails. Use it for "
                "anything that ships: a deploy command's exit code alone is "
                "not evidence that the thing is deployed."
            ),
        },
        "spec": {
            "type": "object",
            "description": (
                "Kind-specific criterion. command: {command, expected_exit_code?, "
                "timeout_seconds?, artifacts?: [workspace-relative paths]}. "
                "artifacts bind a passing command to observed output hashes for delivery. "
                "artifact: {path, sha256?, min_size_bytes?}. "
                "judge: {question, required_verdict}. manual: {instructions}. "
                "deployment: {deploy:{command,timeout_seconds?}, expected_sha?, "
                "revision?:{command} reading the running revision back, "
                "container_health?:{command,expect?}, "
                "route?:{url,expect_status?,expect_body_contains?}, "
                "smoke?:{command}, rollback?:{command}} — declare at least one "
                "check beyond the deploy itself."
            ),
            "additionalProperties": True,
        },
    },
    "required": ["kind", "spec"],
    "additionalProperties": False,
}


class TaskDeclareTool(Tool):
    """Schema-only builtin; execution lives in the runner dispatch branch."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"task_declare"``.
        """
        return "task_declare"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Declare the unit of work you are starting, with a checkable "
            "definition of done, and begin an attempt on it. The task is "
            "durable: it outlives this session, survives a restart, and is "
            "closed later with a verdict and a reason. Declaring is refused "
            "if the acceptance criterion is not usable — state what 'done' "
            "means before doing the work, not after. Returns the task id and "
            "state, or the refusal with its reason codes."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Tool schema for declaring and starting a task.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "goal": {
                            "type": "string",
                            "maxLength": 4096,
                            "description": "What is being asked for, in plain words.",
                        },
                        "acceptance": _ACCEPTANCE_SCHEMA,
                        "max_attempts": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 20,
                            "description": (
                                "Attempt budget, default 1. Once spent the task can "
                                "only be closed, not restarted."
                            ),
                        },
                        "parent_task_id": {
                            "type": "string",
                            "maxLength": 64,
                            "description": (
                                "The task this one was decomposed from, when "
                                "breaking larger work into pieces."
                            ),
                        },
                    },
                    "required": ["goal", "acceptance"],
                    "additionalProperties": False,
                },
            },
        }


class TaskCheckTool(Tool):
    """Schema-only builtin; execution lives in the runner dispatch branch."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"task_check"``.
        """
        return "task_check"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Record what evaluating the task's acceptance criterion actually "
            "found — including when it failed. The record is append-only and "
            "is stamped with the running attempt, so it cannot be reused to "
            "close a later attempt. It is recorded as reported by you, not as "
            "observed by the platform: a criterion whose kind is 'manual' "
            "still needs a person, and a task cannot be closed as succeeded "
            "without a passing check on the current attempt."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Tool schema for recording one acceptance check.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "maxLength": 64,
                            "description": "The task the check was performed for.",
                        },
                        "outcome": {
                            "type": "string",
                            "enum": _CHECK_OUTCOMES,
                            "description": (
                                "What the evaluation found. Record 'failed' "
                                "honestly — a failed check is evidence too, and "
                                "the attempt can be retried within its budget."
                            ),
                        },
                        "detail": {
                            "type": "object",
                            "description": (
                                'Kind-specific facts, e.g. {"exit_code": 0} for a '
                                'command or {"verdict": "APPROVE"} for a judge. '
                                "When a previous attempt failed, the platform refuses "
                                "to re-run the criterion until this names the cause "
                                'being answered: cause_fix = {"addresses": '
                                '"<failure_signature from the retry message>", '
                                '"change": "<what you changed and why it addresses '
                                'that cause>"}. When the criterion cannot be '
                                "evaluated because the work waits on someone else, "
                                'report outcome "blocked" with blocker = {"kind": '
                                '"external"|"approval", "waiting_on": "<what must '
                                'happen>"}; the task pauses and spends no attempt.'
                            ),
                            "additionalProperties": True,
                        },
                        "evidence": {
                            "type": "string",
                            "maxLength": 4096,
                            "description": (
                                "Where the outcome can be re-read: a log path, an "
                                "artifact digest, a session id."
                            ),
                        },
                    },
                    "required": ["task_id", "outcome"],
                    "additionalProperties": False,
                },
            },
        }


class TaskCloseTool(Tool):
    """Schema-only builtin; execution lives in the runner dispatch branch."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"task_close"``.
        """
        return "task_close"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Close a task with a verdict and a reason. 'succeeded' is refused "
            "unless a passing acceptance check is already recorded on the "
            "attempt that is running — success is a fact about evidence, not a "
            "claim. Use 'failed' when the work was attempted and the criterion "
            "was not met, and 'abandoned' when it was dropped. A closed task "
            "cannot be reopened, so the reason is the record."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Tool schema for closing a task.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "maxLength": 64,
                            "description": "The task to close.",
                        },
                        "state": {
                            "type": "string",
                            "enum": _TERMINAL_STATES,
                            "description": "The verdict.",
                        },
                        "reason": {
                            "type": "string",
                            "maxLength": 1024,
                            "description": (
                                "Why the task closed this way. Required, and kept "
                                "as the durable record. At most 1024 characters — "
                                "state the verdict and its evidence pointer, and "
                                "keep the long narrative in the artifacts the "
                                "acceptance check names. A longer value is refused "
                                "by input validation, which costs the turn."
                            ),
                        },
                    },
                    "required": ["task_id", "state", "reason"],
                    "additionalProperties": False,
                },
            },
        }


class TaskListTool(Tool):
    """Schema-only builtin; execution lives in the runner dispatch branch."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"task_list"``.
        """
        return "task_list"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "List durable tasks: those declared in this session by default, or "
            "every task still open across sessions. Use the open scope after a "
            "restart or a handover to find work that was left unfinished — a "
            "task outlives the session that started it, so the session ending "
            "is not the work ending."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Tool schema for listing tasks.
        """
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
                            "enum": ["session", "open"],
                            "description": (
                                "'session' (default): tasks declared in this "
                                "session. 'open': every task not yet closed, in "
                                "any session."
                            ),
                        },
                        "state": {
                            "type": "array",
                            "maxItems": 6,
                            "items": {"type": "string", "enum": _STATES},
                            "description": "Restrict to these lifecycle states.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "description": "Maximum tasks to return, default 20.",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }
