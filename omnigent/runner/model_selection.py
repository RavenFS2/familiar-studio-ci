"""Separate user intent, routing decisions and observed model identity."""

from typing import Any

from omnigent.codex_model_vocabulary import comparable_model_id

MODEL_SELECTION_MISMATCH = "MODEL_SELECTION_MISMATCH"
MODEL_SELECTION_UNVERIFIED = "MODEL_SELECTION_UNVERIFIED"
SELECTION_SOURCES = frozenset({"user_pin", "router", "forwarder_mirror"})


def has_user_model_pin(conv: Any) -> bool:
    """Treat an unattributed historical override conservatively as a user pin."""
    if not getattr(conv, "model_override", None):
        return False
    source = getattr(conv, "model_selection_source", None)
    if source is not None:
        return source == "user_pin"
    from omnigent.runner.subagent_routing import ROUTING_DECISION_LABEL_KEY

    return not (getattr(conv, "labels", None) or {}).get(ROUTING_DECISION_LABEL_KEY)


def model_selection_mismatch(requested: str | None, observed: str | None) -> bool:
    """Compare known identities using existing catalog spelling normalization."""
    return bool(
        requested and observed and comparable_model_id(requested) != comparable_model_id(observed)
    )


def model_selection_refusal(
    requested: str | None, observed: str | None, source: str | None
) -> str | None:
    """Require observed identity for a selection, including legacy unattributed pins."""
    if source == "forwarder_mirror" or not requested:
        return None
    if not observed or not observed.strip():
        return MODEL_SELECTION_UNVERIFIED
    if model_selection_mismatch(requested, observed):
        return MODEL_SELECTION_MISMATCH
    return None


def selection_evidence(conv: Any) -> dict[str, str | None]:
    """Expose the requested and observed identities without substituting either."""
    return {
        "requested_model": getattr(conv, "model_override", None),
        "observed_model": getattr(conv, "reported_model", None),
        "model_selection_source": getattr(conv, "model_selection_source", None),
        "model_observation_source": getattr(conv, "model_observation_source", None),
    }


def pinned_native_selection(
    model: str,
    installed: list[str],
) -> tuple[str | None, str | None, dict[str, Any] | None, str | None]:
    """Resolve an explicit model to an installed native family without invoking a router."""
    from omnigent.native_coding_agents import native_coding_agent_for_harness
    from omnigent.server.smart_routing import models_in_family

    for harness in installed:
        agent = native_coding_agent_for_harness(harness)
        if agent is not None and models_in_family(harness, [model]):
            return agent.agent_name, model, None, None
    return None, None, None, f"No installed native harness can run pinned model {model}."
