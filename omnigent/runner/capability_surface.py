"""Fail closed before a harness can run without its framework capabilities."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from omnigent.runtime.capability_activation import compile_capability_plan
from omnigent.spec.types import AgentSpec


def materialize_capabilities(
    spec: AgentSpec | None, *, workdir: Path | None
) -> list[dict[str, Any]]:
    """Resolve the mandatory tool surface; callers must not cache failures."""
    if spec is None:
        raise RuntimeError("Failed to resolve the agent spec for this turn.")
    from omnigent.tools.manager import ToolManager

    try:
        schemas = ToolManager(spec, workdir=workdir).get_tool_schemas()
    except (ImportError, ValueError, RuntimeError) as exc:
        raise RuntimeError(
            "required framework capability schemas could not be materialized"
        ) from exc
    names = {
        name
        for schema in schemas
        if isinstance(schema, dict)
        and isinstance(schema.get("function", schema), dict)
        and isinstance(name := schema.get("function", schema).get("name"), str)
    }
    missing = set(compile_capability_plan(spec).builtin_tools) - names
    if missing:
        raise RuntimeError(f"required framework capability schemas missing: {sorted(missing)}")
    return schemas
