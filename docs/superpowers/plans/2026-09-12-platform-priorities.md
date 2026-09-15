# Platform Reliability Priorities Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn task completion, recovery, admission, packaging, and harness extension seams into bounded, observable platform behavior without rebuilding or restarting the installed desktop runtime.

**Architecture:** Keep task lifecycle authority in the server/store and runner authority in the tunnel binding. `HostStore` is the durable cross-replica source for host liveness, harness readiness, and the host-advertised seat ceiling; the live registry is a delivery cache only. A server-owned admission ledger supplies atomic reservations and scoped provider cooldowns. Add small pure classifiers where possible, then expose them through existing task APIs rather than creating a second scheduler or state store. Keep harness-specific launch data at the plugin seam and prove moves with the existing runner dispatch contract tests.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy, pytest, Electron/Node test runner, PowerShell.

## Global Constraints

- Work only in `D:\FS-worktrees\platform-priorities-20260912` on `codex/platform-priorities-20260912`; fast-forward only reviewed commits into `C:\FamiliarStudio-build`.
- Do not call the desktop release build, install, restart the desktop process, or alter its state/configuration.
- A platform-observed acceptance result must be attributable to the currently bound runner; human attestation remains a separate provenance tier.
- Recovery must never replay a task after an observed external effect; uncertain work becomes attention-required.
- Do not add dependencies or a background scheduler service.

---

### Task 1: Bind platform-observed acceptance to the task runner (P0)

**Files:**
- Modify: `omnigent/stores/task_store/__init__.py`
- Modify: `omnigent/stores/task_store/sqlalchemy_store.py`
- Modify: `omnigent/server/routes/tasks.py`
- Modify: `omnigent/runner/acceptance_execution.py`
- Test: `tests/server/routes/test_tasks.py`
- Test: `tests/runner/test_acceptance_execution.py`

**Interfaces:**
- Produces `TaskStore.record_platform_check_for_runner(task_id, runner_id, outcome, detail, evidence)`.
- The route derives `runner_id` only from `X-Omnigent-Runner-Tunnel-Token`; generic callers may record `agent_reported` or `human_attested`, never `platform_observed`.

- [x] Write route tests: anonymous platform provenance is forbidden; an incorrect runner binding is forbidden; the bound runner records a platform observation.
- [x] Add a compare-and-swap store method which checks the task conversation's current runner id before appending the check.
- [x] Route `platform_observed` through that method; preserve existing validation and error shapes for other provenance tiers.
- [x] Prove the real runner/server lifecycle accepts the current binding and rejects a stale runner.
- [x] Run focused route/store/runner tests and commit `62099d2 fix: fence platform acceptance observations to bound runners`.

### Task 2: Make runner-loss recovery actionable but non-replaying (P0)

**Files:**
- Create: `omnigent/task_metrics/recovery.py`
- Modify: `omnigent/stores/task_store/__init__.py`
- Modify: `omnigent/stores/task_store/sqlalchemy_store.py`
- Modify: `omnigent/server/routes/tasks.py`
- Test: `tests/task_metrics/test_recovery.py`
- Test: `tests/server/routes/test_tasks.py`

**Interfaces:**
- Produces `RecoveryCandidate(task_id, conversation_id, state, reason, action)` where `action` is exactly `resume_check`, `attention_required`, or `none`.
- `GET /v1/tasks/recovery` returns only open candidates; it writes nothing and never launches a session.

- [x] Write classifier tests for runner-loss ready tasks, stale draft tasks, active running tasks, and tasks with exhausted budget.
- [x] Add a bounded store query for open task recovery facts, including conversation binding, current runner, timestamps, and the latest platform interruption check.
- [x] Classify only a runner-loss task with remaining budget and a machine-checkable criterion as `resume_check`; classify stale drafts and unknown/active work as `attention_required`.
- [x] Add the read-only route and route tests showing no lifecycle transition occurs when it is read.
- [x] Run focused task-metric/store/route tests and commit `fd7bb40 feat: expose safe task recovery queue`.

### Task 3: Admit work against server-owned durable admission facts (P1)

**Files:**
- Create: `omnigent/stores/admission_store.py`
- Create: `omnigent/db/migrations/versions/<revision>_add_provider_admission_state.py`
- Modify: `omnigent/stores/host_store.py`
- Modify: `omnigent/stores/task_store/sqlalchemy_store.py`
- Modify: `omnigent/server/routes/_sessions/orchestration.py`
- Test: `tests/stores/test_admission_store.py`
- Test: `tests/server/routes/test_session_admission.py`

**Interfaces:**
- `HostStore` is authoritative for host liveness and advertised harness readiness.
- `TaskStore` derives occupied seats from currently running runner leases on that host.
- `AdmissionStore` owns provider-family cooldown rows, including an expiry and the account/host scope that made the refusal meaningful. It replaces no harness-local retry state; it supplies the server scheduler only.
- A host advertises `max_concurrent_runners` from its local `host:` configuration on `host.hello`; the server persists it in `HostStore`. `None` means no admission policy is configured, never an invented limit.
- The server reserves a host seat atomically before dispatch, then releases it on dispatch failure or runner completion. Host seat limits are explicit configuration, never a hidden default.

- [ ] Write RED store/route tests for offline hosts, missing readiness, an occupied configured seat, active provider cooldown, reservation race, release, and deterministic preferred-host selection.
- [ ] Persist only scheduler-scoped cooldown facts with a bounded expiry; do not copy prompts, provider errors, credentials, or harness-local state.
- [ ] Make dispatch consume one transactionally reserved durable seat and release it on every pre-launch failure path; a runner completion/exit releases the lease.
- [ ] Run focused store and session-admission tests plus ruff, independent review, then commit `feat(orchestration): reserve durable host admission seats`.

### Task 4: Turn packaged desktop opening into an executable startup gate (P1)

**Files:**
- Modify: `web/electron/src/packaged_backend.js`
- Modify: `tests/server/test_app.py`
- Modify: `web/electron/test/packaged_backend.test.js`

**Interfaces:**
- Produces `verifyNavigation(baseUrl)` in the packaged backend manager, executed only after launch-token identity proof succeeds.
- It requires root and a client route to return HTML, a missing static asset to remain JSON 404, and an API miss to remain JSON 404.

- [x] Add assertions to the server and packaged-backend tests for all four navigation cases.
- [x] Add the named manager probe that names the failing path, status, and content type.
- [x] Invoke the probe only after the existing launch-token identity proof; startup kills only its owned child on failure.
- [x] Run focused Python and Node tests, complete independent review, and merge with the current plan receipt.

### Task 5: Move a first-party spawn builder onto the plugin seam (P2)

**Files:**
- Create: `omnigent/runtime/harnesses/codex_spawn_env.py`
- Modify: `omnigent/runtime/workflow.py`
- Modify: `omnigent/harness_plugins.py`
- Modify: `omnigent/runner/app.py`
- Test: `tests/runtime/test_provider_spawn_env.py`
- Test: `tests/runner/test_app.py`

**Interfaces:**
- Produces `build_codex_spawn_env(spec, *, cwd, workdir)` registered as the Codex `spawn_env_builder`.
- The generic runner registry loads it; no Codex-specific branch remains in `runner/app.py`.

- [ ] Capture the existing Codex environment output in a RED/green differential test for model, provider, skills, cwd, bundle directory, OS environment, retry policy, and config path override.
- [ ] Move the implementation and its direct helper imports into the Codex-owned module, retaining generic provider-resolution helpers in `workflow.py`.
- [ ] Register the builder in `HarnessContribution`; delete only the matching runner branch after its registry path is exercised.
- [ ] Run the focused runtime/runner tests and commit `refactor(harness): register Codex spawn builder`.

## Verification and integration

- [ ] Run each task's focused RED/GREEN suite and `ruff check` on changed Python files.
- [ ] Perform an independent five-axis review of each commit before merging.
- [ ] Fast-forward reviewed commits into the canonical branch, append LANES and BUILD-LEDGER receipts, and verify canonical is clean.
- [ ] Do not build, install, redeploy, or claim live delivery; source integration remains the final state of this program.
