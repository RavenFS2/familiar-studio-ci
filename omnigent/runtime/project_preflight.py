"""Host-local discovery evidence for pinned project routes, never inference proof."""

from __future__ import annotations

from typing import Any

from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec, ProviderAuth


def preflight_routes(routes: dict[str, dict[str, str]]) -> dict[str, dict[str, Any]]:
    from omnigent.model_catalog import catalog_for_spec, resolve_model_provider
    from omnigent.model_override import normalize_model_for_provider

    workers = []
    for name, route in routes.items():
        executor = ExecutorSpec(model=route["model"] or None, config={"harness": route["harness"]})
        if route.get("provider"):
            executor.auth = ProviderAuth(name=route["provider"])
        workers.append(AgentSpec(spec_version=1, name=name, executor=executor))
    catalog = catalog_for_spec(AgentSpec(spec_version=1, sub_agents=workers), include_self=False)
    result = {}
    for (name, route), worker in zip(routes.items(), workers, strict=True):
        row = catalog.get(name, {})
        verified = row.get("verified") is True
        models = row.get("models")
        provider = resolve_model_provider(worker, route["harness"])
        resolved_model = normalize_model_for_provider(route["model"], provider.kind)
        pin = isinstance(models, list) and any(
            isinstance(model, dict) and model.get("id") == resolved_model for model in models
        )
        unavailable = any(row.get(key) is False for key in ("ready", "installed", "authenticated"))
        unavailable = unavailable or (verified and not pin)
        status = (
            "unavailable" if unavailable else "verified_catalog" if verified and pin else "unknown"
        )
        # Keep free-text provider errors and credentials out of the project protocol.
        facts = {key: row.get(key) for key in ("installed", "authenticated", "reachable", "ready")}
        facts.update(
            status=status,
            configured_model_available=pin if verified else None,
            inference_verified=False,
        )
        result[name] = {**route, "readiness": facts}
    return result
