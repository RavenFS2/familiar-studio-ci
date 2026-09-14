"""Planner/executor split — spec-layer data.

An agent opts into a pre-turn planning step by declaring a top-level
``planner:`` block. When present, the runtime makes ONE inference call
to the planner's model *before* the executing harness runs the turn,
and feeds the returned plan into that turn as an extra instruction. The
planning model can be a different provider/family than the executing
harness — the point of the feature: plan with model X, execute with
harness Y (see ``examples/fs-planner-lab``).

This module holds only what the spec layer needs: the parsed
:class:`PlannerSpec`. Everything runtime — selecting trusted provider
configuration, making the inference call, and injecting the plan — lives
in the runtime layer (``omnigent/runtime/harnesses/_executor_adapter.py``)
and enters the turn through the existing per-request-instruction slot,
never through :attr:`AgentSpec.instructions`.

Presence of a :class:`PlannerSpec` on :class:`AgentSpec` means planning
is enabled; a disabled subsystem is ``None``. No existing agent carries
the block, so the runtime path is inert for every agent that does not
opt in.
"""

from __future__ import annotations

from dataclasses import dataclass

# A planner call is a single strategic-planning turn, not a coding loop;
# a short instruction keeps it cheap and focused when the bundle does not
# override it. The executing harness still owns the real work.
DEFAULT_PLANNER_INSTRUCTIONS = (
    "You are a planning model. Read the user's request and the agent's own "
    "instructions, then write a short, concrete plan the executing agent will "
    "follow: the goal in one line, then the ordered steps, then the risks or "
    "unknowns to check first. Do not do the work or call tools — only plan. "
    "Be brief; the executor reads this before every action."
)


@dataclass(frozen=True)
class PlannerSpec:
    """
    Parsed planner settings for one agent.

    :param model: Provider-prefixed model string for the planning call,
        e.g. ``"anthropic/claude-opus-5"`` or
        ``"openrouter/deepseek/deepseek-r1"``. Required — a planner
        block without a model is meaningless.
    :param instructions: Optional override for the planner's system
        prompt. ``None`` uses :data:`DEFAULT_PLANNER_INSTRUCTIONS`.
    Provider endpoints and secret references are deliberately absent: an
    untrusted agent bundle may choose a model, but transport and credentials
    come only from the platform's trusted provider configuration.
    """

    model: str
    instructions: str | None = None
    # Hard wall-clock budget for the single planning call, in seconds. ``None``
    # uses the runtime default. Different models need different budgets — a big
    # or rate-limited model may legitimately need longer than the default while
    # a fast one should be kept short.
    timeout_s: float | None = None
