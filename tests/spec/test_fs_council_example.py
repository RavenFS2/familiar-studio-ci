"""Parse-only regression guard for the fs-council example bundle.

fs-council is the reference chair-coordinator bundle for the startup
protocol (``examples/fs-council/``): a council of coordinators must be
possible on its roster, its council seats must be dispatchable, and its
startup-council skill must be discovered from the bundle. These checks
are non-live so they run in the default suite; the protocol logic
itself is covered by ``tests/orchestration/``.
"""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.policies.function import resolve_function_policy
from omnigent.spec.parser import parse
from omnigent.spec.types import FunctionPolicySpec

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS_COUNCIL_DIR = _REPO_ROOT / "examples" / "fs-council"


def test_fs_council_bundle_parses_with_startup_council_skill() -> None:
    spec = parse(_FS_COUNCIL_DIR)
    assert spec.name == "fs-council"
    assert sorted(skill.name for skill in spec.skills) == ["startup-council"]


def test_fs_council_roster_spans_two_model_families() -> None:
    """A cross-family council must be possible on the declared roster.

    ``claude_code`` (Anthropic family) and ``codex`` (OpenAI family) are
    the minimum two-vendor roster; a single-family roster would make
    every council DEGRADED and every cross-vendor review impossible.
    """
    spec = parse(_FS_COUNCIL_DIR)
    names = [sub.name or "" for sub in spec.sub_agents]
    assert sorted(names) == ["claude_code", "codex"]
    harness_kinds = {sub.executor.harness_kind for sub in spec.sub_agents}
    assert len(harness_kinds) == 2, (
        f"fs-council's two seats must run different harness families; got {sorted(harness_kinds)}."
    )


def test_fs_council_declares_its_roster_as_dispatchable_agents() -> None:
    spec = parse(_FS_COUNCIL_DIR)
    assert sorted(spec.tools.agents) == ["claude_code", "codex"]
    # The chair dispatches only its declared roster: no free-form spawn.
    assert spec.spawn is False


def test_fs_council_prompt_binds_the_deterministic_checker() -> None:
    """The chair's authority is the checker, not its own confidence."""
    spec = parse(_FS_COUNCIL_DIR)
    assert spec.instructions is not None
    assert "omnigent.orchestration.checker" in spec.instructions


def _function_policies() -> dict[str, FunctionPolicySpec]:
    """Index the bundle's function policies by declared name."""
    spec = parse(_FS_COUNCIL_DIR)
    return {
        policy.name: policy
        for policy in (spec.guardrails.policies if spec.guardrails else [])
        if isinstance(policy, FunctionPolicySpec)
    }


def test_the_startup_kernels_are_declared_on_the_write_path() -> None:
    """A kernel nobody declared is a kernel nobody runs.

    The startup kernels used to be reachable only through
    ``python -m omnigent.orchestration.checker``, which the skill asks the
    chair to run. This asserts the bundle attaches them itself.
    """
    policies = _function_policies()
    assert "startup_governance" in policies
    reference = policies["startup_governance"].function
    arguments = reference.arguments or {}
    assert arguments.get("report_only") is False, "a watching gate decides nothing"
    declared = {kernel["name"] for kernel in arguments.get("kernels", [])}
    assert declared == {"startup_stage_document", "startup_stage_edit"}


def test_the_declared_gate_refuses_an_illegal_blueprint() -> None:
    """End to end on the shipped bundle, not on a test-built gate.

    ``effort: max`` is hard-denied by the team-blueprint kernel. Writing
    that receipt must fail here even though nothing ran the checker.
    """
    evaluator = resolve_function_policy(_function_policies()["startup_governance"])._callable
    blueprint = {
        "blueprint_id": "bp-1",
        "version": 1,
        "parent_version": None,
        "tier": "orchestrated_project",
        "roster": [
            {
                "agent_name": "dev-1",
                "role_key": "developer",
                "provider_family": "openai",
                "mutation_class": "source",
                "scope": "src/dev-1",
                "effort": "max",
                "reason": "writer",
                "evaluative": False,
            }
        ],
        "review_bindings": [],
    }
    event = {
        "type": "tool_call",
        "target": "sys_os_write",
        "data": {
            "name": "sys_os_write",
            "arguments": {
                "path": ".fs-council/blueprint.json",
                "content": json.dumps(blueprint),
            },
        },
        "context": {"actor": {}, "usage": {}, "labels": {}},
        "session_state": {},
    }
    assert (evaluator(event) or {}).get("result") == "DENY"
