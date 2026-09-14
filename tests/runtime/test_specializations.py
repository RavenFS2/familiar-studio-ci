import pytest

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.orchestration.specializations import SpecializationError, resolve_profile
from omnigent.runtime.specializations import (
    enrich_specialized_member,
    require_specialization_tools,
)
from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec


def worker(name="worker", harness="codex", os_env=True):
    return AgentSpec(
        spec_version=1,
        name=name,
        executor=ExecutorSpec(model="gpt-test", config={"harness": harness}),
        os_env=OSEnvSpec(type="caller_process", cwd=".") if os_env else None,
    )


def test_server_selects_real_declared_worker_and_replaces_forged_snapshot():
    spec = AgentSpec(spec_version=1, sub_agents=[worker("missing", os_env=False), worker("ready")])
    member = enrich_specialized_member(
        {
            "role": "worker",
            "route": "auto",
            "task_kind": "design.ui",
            "specialization": {"forged": True},
        },
        spec,
    )
    assert member["route"] == "ready"
    assert member["specialization"] == resolve_profile("design.ui").snapshot()
    require_specialization_tools(spec.sub_agents[1], member["specialization"])


def test_real_tool_manager_detects_missing_os_tools():
    with pytest.raises(SpecializationError, match="missing_dependency"):
        require_specialization_tools(worker(os_env=False), resolve_profile("backend").snapshot())


def test_auto_requires_task_kind_and_generic_members_reject_injected_snapshot():
    spec = AgentSpec(spec_version=1, sub_agents=[worker()])
    with pytest.raises(SpecializationError, match="task_kind"):
        enrich_specialized_member({"route": "auto"}, spec)
    assert "specialization" not in enrich_specialized_member(
        {"route": "worker", "specialization": {"instructions": "forged"}}, spec
    )


def test_coordinator_cannot_acquire_worker_profile():
    spec = AgentSpec(spec_version=1, sub_agents=[worker()])
    with pytest.raises(SpecializationError, match="worker"):
        enrich_specialized_member(
            {"role": "technical", "route": "auto", "task_kind": "backend"}, spec
        )


def test_framework_directs_autonomous_specialization_and_bounded_repair():
    from omnigent.runtime.capability_activation import compile_capability_plan

    instructions = " ".join(
        compile_capability_plan(AgentSpec(spec_version=1, spawn=True)).framework_instructions
    )
    assert "task_kind" in instructions
    assert "ordinary engineering decisions" in instructions
    assert "attempt budget" in instructions


def test_preflight_never_starts_an_os_environment(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("preflight must not fork or start a container")

    monkeypatch.setattr("omnigent.inner.os_env.create_os_environment", forbidden)
    require_specialization_tools(worker(), resolve_profile("backend").snapshot())


def test_auto_skips_a_model_incompatible_with_its_harness():
    wrong = worker("a-wrong")
    wrong.executor.model = "gemini-test"
    root = AgentSpec(spec_version=1, sub_agents=[wrong, worker("z-compatible")])
    result = enrich_specialized_member(
        {"role": "worker", "task_kind": "design.ui", "route": "auto"}, root
    )
    assert result["route"] == "z-compatible"
