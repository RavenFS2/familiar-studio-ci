# Autonomous specializations implementation plan

**Goal:** Resolve task specializations autonomously through the existing project consumer, with durable server-owned profiles and fail-closed dependencies.

**Architecture:** A versioned profile registry selects compatible declared workers. Server enrichment pins the profile; reservations retain that snapshot; delegation delivers the workflow through the existing assignment and checks tool availability before dispatch. Existing task/admission/policy owns execution and recovery.

**Tech stack:** Python, dataclasses, FastAPI, existing SQLite governance store, pytest.

**Spec:** docs/superpowers/specs/2026-09-13-autonomous-specializations-design.md.

## Constraints

No installed/runtime/config changes. No duplicate admission, scheduler or store. Merge authorized. Own worktree only. Preserve generic routes. Do not claim profile instructions alone enforce visual quality. Execute locally without subagents.

## Tasks

- [x] Registry/resolver: create omnigent/orchestration/specializations.py, test tests/orchestration/test_specializations.py. Immutable version/digest, exact task kinds, compatible route selection, unknown/missing dependency failures; snapshot validation. RED: import missing module, then implement and GREEN.
- [x] Materialized route support: create omnigent/runtime/specializations.py. Use real ToolManager schemas and harness capability declarations. Only select tools that already exist under a declared worker; no credential copying. Tests use AgentSpec and ToolManager.
- [x] Consumer: integrate server project_governance enrichment and reserve/bind recheck; orchestration reservation snapshots; runner catalog, preflight, member prompt. Tests cover real durable store save/reload, forged metadata, stale dependency, generic compatibility and delegation input. Run existing project governance regressions.
- [x] Documentation and exact-diff review: document auto route/profile protocol and measured limits; focused Ruff/type checks. Recheck canonical drift, integrate by merge only with clean trees, record exact SHA in own lane. Package/live delivery remains separate.

## Contract examples

```python
profile = resolve_profile("design.ui")
assert profile.snapshot()["digest"]
```

```python
member = {"task_kind": "design.ui", "route": "auto", "role": "worker"}
# Server chooses a compatible configured route and replaces caller snapshot.
```

Consumer acceptance includes unknown profile, missing browser tool, unsupported image input, spoofed snapshot, profile revision with a bound session, isolation between projects, and catalog availability. Existing durable Task and observed task checks remain mandatory.
