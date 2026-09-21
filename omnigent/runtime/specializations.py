"""Specialization resolution against trusted specs, without issuing new grants."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_plugins import harness_capabilities
from omnigent.model_override import model_family_mismatch
from omnigent.orchestration.specializations import (
    SpecializationError,
    resolve_profile,
    select_route,
    validate_snapshot,
)
from omnigent.spec import AgentSpec

SpecializationSpecResolver = Callable[[str], Awaitable[AgentSpec | None]]


def declared_specialization_routes(spec: AgentSpec) -> dict[str, dict[str, Any]]:
    """Describe structural eligibility without starting a host environment.

    ToolManager performs the actual materialization on the dispatch host. Browser
    schema availability does not assert a connected desktop browser or model quota.
    """
    from omnigent.runtime.project_routes import project_routes

    capabilities = harness_capabilities()
    # The same configured provenance the roster records, so a declared route
    # can be matched against an observed provider cooldown lane.
    provenance = project_routes(spec)
    routes = {}
    for worker in spec.sub_agents:
        if not worker.name:
            continue
        harness = str(worker.executor.config.get("harness", worker.executor.type))
        cap = capabilities.get(canonicalize_harness(harness) or harness)
        names = {"browser_navigate", "browser_snapshot", "browser_screenshot"}
        if getattr(worker, "os_env", None) is not None:
            names.update({"sys_os_read", "sys_os_write", "sys_os_view_image"})
        facts = provenance.get(worker.name, {})
        routes[worker.name] = {
            "model_compatible": not bool(
                model_family_mismatch(harness, worker.executor.model or "")
            ),
            "tools": sorted(names),
            "images": cap.images if cap else None,
            "instruction_delivery": cap.instruction_delivery.value if cap else "unknown",
            "provider_family": facts.get("provider_family"),
            "account_key": facts.get("account_key"),
        }
    return routes


def enrich_specialized_member(
    member: dict[str, Any],
    spec: AgentSpec,
    cooldown_map: Mapping[tuple[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Discard caller snapshot claims and resolve the exact trusted profile.

    ``cooldown_map`` steers automatic route selection away from a provider
    lane observed to be rate-limited or quota-exhausted; a route the caller
    pinned explicitly is never refused for a cooldown.
    """
    result = {key: value for key, value in member.items() if key != "specialization"}
    kind = member.get("task_kind")
    if kind is None:
        if member.get("route") == "auto":
            raise SpecializationError("task_kind is required for automatic specialization")
        return result
    if member.get("role") != "worker":
        raise SpecializationError("specialization requires a worker role")
    profile = resolve_profile(kind)
    requested = member.get("route", "auto")
    if not isinstance(requested, str):
        raise SpecializationError("unknown_route: expected a route name or auto")
    result["route"] = select_route(
        profile, declared_specialization_routes(spec), requested, cooldown_map=cooldown_map
    )
    result["specialization"] = profile.snapshot()
    return result


def recheck_specialized_member(member: dict[str, Any], spec: AgentSpec) -> None:
    snapshot = member.get("specialization")
    if snapshot is None:
        return
    pinned = validate_snapshot(snapshot)
    profile = resolve_profile(pinned["id"])
    select_route(profile, declared_specialization_routes(spec), member["route"])


def require_specialization_tools(worker: AgentSpec, snapshot: dict[str, Any]) -> None:
    """Build real schemas on the host without executing tools or starting a sandbox."""
    from omnigent.runtime.schema_environment import SchemaEnvironment
    from omnigent.tools.manager import ToolManager

    pinned = validate_snapshot(snapshot)
    manager = None
    try:
        env = SchemaEnvironment(worker.os_env, Path(".")) if worker.os_env is not None else None
        manager = ToolManager(worker, os_env=env)
        names = {schema["function"]["name"] for schema in manager.get_tool_schemas()}
        missing = set(pinned["required_tools"]) - names
        if missing:
            raise SpecializationError("missing_dependency: " + ", ".join(sorted(missing)))
    except SpecializationError:
        raise
    except Exception as exc:
        # Provider configuration exceptions can contain credentials or paths.
        raise SpecializationError(
            "missing_dependency: tool surface could not be materialized"
        ) from exc
    finally:
        if manager is not None:
            manager.shutdown()
