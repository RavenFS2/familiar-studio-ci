"""Declared worker provenance for project organization admission."""

from __future__ import annotations

import re

from omnigent.harness_aliases import canonicalize_harness
from omnigent.model_override import model_family_mismatch
from omnigent.spec import AgentSpec

_FAMILIES = {
    "claude": "anthropic",
    "gpt": "openai",
    "codex": "openai",
    "gemini": "google",
    "grok": "xai",
    "qwen": "qwen",
    "deepseek": "deepseek",
    "glm": "zhipu",
    "kimi": "moonshot",
    "minimax": "minimax",
    "mistral": "mistral",
    "nemotron": "nvidia",
}
_SUBSCRIPTIONS = {
    "claude-sdk": "anthropic",
    "claude-native": "anthropic",
    "claude": "anthropic",
    "codex": "openai",
    "codex-native": "openai",
    "grok": "xai",
    "grok-native": "xai",
    "antigravity-native": "antigravity",
    "antigravity": "antigravity",
    "goose": "goose",
    "kiro": "kiro",
    "kiro-native": "kiro",
}


def configured_model_family(model: str) -> str:
    """Identify a known model family, leaving ambiguous names ineligible."""
    tokens = re.split(r"[^a-z0-9]+", model.lower())
    families = {
        family
        for token in tokens
        for prefix, family in _FAMILIES.items()
        if token == prefix or re.fullmatch(re.escape(prefix) + r"\d+[a-z0-9]*", token)
    }
    return next(iter(families)) if len(families) == 1 else "unknown"


def project_routes(spec: AgentSpec) -> dict[str, dict[str, str]]:
    """Return configured provenance, never a claim of live account readiness.

    Unknown or unpinned models cannot supply an independent council vote.
    Unresolved authentication shares a conservative single account bucket.
    """
    routes = {}
    for worker in spec.sub_agents:
        if not worker.name:
            continue
        executor = worker.executor
        model = executor.model or ""
        family = configured_model_family(model)
        harness = str(executor.config.get("harness", executor.type))
        if model and model_family_mismatch(harness, model):
            family = "unknown"
        provider = getattr(executor.auth, "name", None)
        account_harness = (
            (canonicalize_harness(harness) or harness)
            .removesuffix("-native")
            .removeprefix("native-")
        )
        account = (
            f"provider:{provider}"
            if provider
            else f"subscription:{_SUBSCRIPTIONS.get(account_harness, 'default')}"
        )
        routes[worker.name] = {
            "provider_family": family,
            "model": model,
            "account_key": account,
            "harness": harness,
            "provider": provider or "",
        }
    return routes
