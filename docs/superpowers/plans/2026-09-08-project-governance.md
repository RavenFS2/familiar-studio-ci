# Project governance implementation plan

Проверено: 2026-09-08.
For agentic workers: execute the authorized DAG with isolated scopes, RED/GREEN receipts and independent review.

Goal: ship chat preparation, a three-family council and a persistent specialist hierarchy using the existing worker harnesses.
Architecture: pure versioned organization transitions, transactional server persistence, session-relative tools and guarded existing dispatch. No new UI.
Tech stack: Python, SQLAlchemy/Alembic, FastAPI, current runner/httpx and pytest.
Spec: ../specs/2026-09-08-project-governance.md

## DAG and ownership

1. Domain owner council_reachability: `omnigent/orchestration/project_governance.py`, `tests/orchestration/test_project_governance.py`. Defines initial_state(root_session_id, passport, members, limits), transition(state, actor_session_id, action, payload), view(state, actor_session_id). All return JSON-serializable dicts; refuse with GovernanceError(ValueError). Three council roles product/technical/delivery; manager and worker roles; stable member id and worker route. Test readiness, blind visibility, attributed discussion, hierarchy, bounded memory, revisions and dispatch reservations.
2. Persistence owner delegation_reachability, consumes domain: new `omnigent/stores/project_governance_store.py`, `omnigent/server/routes/project_governance.py`, dedicated DB model/migration and additive server app registration; corresponding focused tests. API GET `/v1/project-governance/{session_id}` returns current organization or null; POST same path accepts `{action,payload,expected_revision}` and invokes domain with caller session. Storage locates root/member session and uses optimistic update, workspace scoping and normal session authorization. No cli.py changes (owned by cloud-provider lane).
3. Root owner: new `omnigent/tools/builtins/project_governance.py`, new `omnigent/runner/project_governance.py`, registration in builtins registry/capability_activation and additive hooks in tool_dispatch. project_manage transports transitions; project_delegate obtains reservation, resolves authorized root worker spec, launches with existing dispatcher, binds returned session. Member charter/passport/memory is prepended as project data. Reject direct bypasses for managed sessions. Focused tool/runner tests include full HTTP/store flow.
4. Root integration: run domain, store, route and runner tests; lint changed files and verify imports use this worktree. Independent reviewer receives exact diff and spec. Fix blockers, commit clean candidate and write LANES/BUILD-LEDGER handoff. Canonical merge/build/install require separate ownership.

## Verification method

Each owner writes focused behavioral tests first and records the failing command before production edits. Then implement and rerun the same tests. Database tests use temporary SQLite, route tests use local test clients, dispatch uses fake transport. Do not run the entire platform suite or touch live state. Use canonical Windows test Python with worktree cwd and explicit PYTHONPATH after checking `omnigent.__file__`; alternatively use an isolated WSL test environment. Commit only after independent review and required scoped hooks.
