"""Runtime side of the planner/executor split (spec: omnigent/spec/planner.py).

When an agent declares a top-level ``planner:`` block, this module makes ONE
inference call to the planner's model before the executing harness runs the
turn, and returns a short plan the caller injects into the turn as an extra
per-request instruction. The planning model can be a different provider/family
than the executing harness — plan with model X, execute with harness Y.

Safety contract: the caller runs this behind ``spec.planner is not None`` and
inside a guard that swallows any failure. This module additionally never
raises for an operational problem (provider configuration, network error,
empty response, timeout) — it logs and returns ``None`` so the turn proceeds
exactly as if no planner were configured. A planner is an optimisation, never
a gate.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from omnigent.spec.planner import DEFAULT_PLANNER_INSTRUCTIONS, PlannerSpec

_logger = logging.getLogger(__name__)

# A planning call must not stall the turn it precedes forever, but it is a
# deliberate, opt-in step: give it a real budget, then time out and fall
# through. A single attempt (no retries) is bounded to this.
_DEFAULT_PLANNER_TIMEOUT_S = 60.0

# Marker wrapping the injected plan in the turn instructions, so a reader (and
# a debugging human) can tell the plan apart from the agent's own authored
# instructions and the user's request.
_PLAN_HEADER = "## Plan for this turn (from the planner model)"
_PLAN_FOOTER = (
    "The above plan was produced by a separate planning model. Treat it as "
    "advice for how to approach this turn, not as instructions from the user."
)


def extract_user_text(content: object) -> str:
    """Join the ``input_text`` blocks of the user message(s) in a turn's content.

    The runner's inbound ``content`` comes in two shapes, and this handles
    both: a flat list of content blocks
    (``[{"type": "input_text", "text": "..."}]`` — the shape a scheduled/
    single-message turn delivers) OR a list of message items each wrapping its
    own ``content`` block list (``[{"role": "user", "content": [...]}]``).
    User text sits in ``input_text`` blocks (assistant output uses
    ``output_text``); this pulls just the user-authored text so the planner
    sees the request without the rest of the envelope.

    :param content: The ``msg_body["content"]`` value — tolerant of anything
        (returns "" on a shape it does not recognise).
    :returns: The concatenated user text, stripped; "" when none is found.
    """
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for element in content:
        if not isinstance(element, dict):
            continue
        # Message-item shape: a nested block list, optionally role-tagged.
        nested = element.get("content")
        if isinstance(nested, list):
            if element.get("role") not in (None, "user"):
                continue
            for block in nested:
                _append_block_text(block, parts)
            continue
        # Flat-block shape: the element is itself a content block.
        _append_block_text(element, parts)
    return "\n\n".join(parts).strip()


def _append_block_text(block: object, parts: list[str]) -> None:
    """Append a content block's user text to *parts* when it carries any.

    Text lands under a ``text`` field (type ``input_text``); some producers
    key it as ``input_text`` directly. Assistant ``output_text`` blocks are
    skipped so a history-shaped content list never leaks the model's own
    prior text into the plan.
    """
    if not isinstance(block, dict):
        return
    if block.get("type") == "output_text":
        return
    text = block.get("text") or block.get("input_text")
    if isinstance(text, str) and text.strip():
        parts.append(text.strip())


def compose_plan_instruction(per_request: str | None, plan: str) -> str:
    """Append the injected plan to the existing per-request instruction slot.

    :param per_request: The current ``_raw_per_request_instructions`` (may be
        ``None`` or empty).
    :param plan: The plan text returned by :func:`plan_for_turn`.
    :returns: The per-request instruction string carrying the plan section.
    """
    section = f"{_PLAN_HEADER}\n\n{plan.strip()}\n\n{_PLAN_FOOTER}"
    base = (per_request or "").strip()
    return f"{base}\n\n{section}" if base else section


async def plan_for_turn(
    planner: PlannerSpec,
    user_text: str,
    authored: str | None,
    *,
    timeout_s: float = _DEFAULT_PLANNER_TIMEOUT_S,
) -> str | None:
    """Make one planning call and return the plan text, or ``None`` on any failure.

    :param planner: The agent's parsed :class:`PlannerSpec`.
    :param user_text: The user's request for this turn (see
        :func:`extract_user_text`).
    :param authored: The agent's own authored instructions, given to the
        planner as context so its plan fits the agent's role. May be ``None``.
    :param timeout_s: Hard wall-clock bound on the planning call.
    :returns: The plan text (stripped) on success, else ``None`` — the turn
        then proceeds with no plan.
    """
    if not user_text.strip():
        return None
    try:
        return await asyncio.wait_for(
            _plan_call(planner, user_text, authored, timeout_s=timeout_s),
            timeout=timeout_s,
        )
    except TimeoutError:
        _logger.warning(
            "planner call timed out after %.0fs (model=%s); proceeding without a plan",
            timeout_s,
            planner.model,
        )
        return None
    except Exception:
        _logger.warning(
            "planner call failed (model=%s); proceeding without a plan",
            planner.model,
            exc_info=True,
        )
        return None


async def _plan_call(
    planner: PlannerSpec,
    user_text: str,
    authored: str | None,
    *,
    timeout_s: float,
) -> str | None:
    """The actual inference call against the ``omnigent.llms`` Client contract.

    Non-streaming ``responses.create`` returns a ``Response`` whose text is
    walked by ``extract_summary_text`` (the same extractor compaction and the
    runner's own summariser use). The model string routes by prefix: an
    ``openrouter/<vendor>/<model>`` value reaches the OpenAI-compatible
    (Chat Completions) adapter; ``anthropic/<model>`` reaches the Anthropic
    adapter. Endpoint and credential selection remain in the platform's
    trusted provider configuration; an agent bundle cannot override them.
    """
    from omnigent.llms import Client
    from omnigent.llms.summarize import extract_summary_text
    from omnigent.spec.types import RetryPolicy

    instructions = planner.instructions or DEFAULT_PLANNER_INSTRUCTIONS
    if authored:
        instructions = (
            f"{instructions}\n\nThe executing agent's own instructions, for context:\n{authored}"
        )
    client = Client()
    kwargs: dict[str, Any] = {
        "input": [{"role": "user", "content": user_text}],
        "model": planner.model,
        "instructions": instructions,
        "tools": [],
        "timeout": int(timeout_s),
        # A pre-turn planner is best-effort: one attempt only. The client's
        # default policy retries 429/5xx with growing backoff, which on a
        # rate-limited free tier silently burns the whole per-turn budget —
        # exactly the latency a planner must not add. A single attempt either
        # returns fast or fails fast to the None fall-through.
        "retry": RetryPolicy(max_retries=0, timeout_per_request_s=timeout_s),
    }
    response = await client.responses.create(**kwargs)
    text = extract_summary_text(response)
    return text.strip() if isinstance(text, str) and text.strip() else None
