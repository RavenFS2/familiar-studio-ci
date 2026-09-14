# Durable Global Admission Implementation Plan

> Execute in `D:\FS-worktrees\durable-global-admission-20260913` on `codex/durable-global-admission-20260913`. Follow TDD: observe each focused test fail for the intended missing behavior before implementation.

**Goal:** Replace process-local production writer admission with one atomic server/SQLite reservation used by `sys_session_send` and `project_delegate`.

**Architecture:** A SQLAlchemy `AdmissionStore` owns immutable reservation history and atomic active-seat admission. A small FastAPI router enforces session authority and exposes acquire/bind/release. Host hello persists an optional explicit admission ceiling. Runner adapters use an async client helper and retain the old in-memory gate only as a fallback for serverless tests/callers.

**Tech stack:** Python 3.12, SQLAlchemy, Alembic, FastAPI/Pydantic, pytest/pytest-asyncio, Ruff, Pyrefly.

---

## Task 1: Define the durable data and store contract

**Files:**

- Create: `omnigent/stores/admission_store.py`
- Modify: `omnigent/db/db_models.py`
- Create: `omnigent/db/migrations/versions/zk9e0f1a2b3c_add_admission_reservations.py`
- Create: `tests/stores/test_admission_store.py`

1. Add failing store tests for sibling/read-only admission, equal/nested refusal, duplicate seat, optional provider/host ceilings, two independent store instances racing on SQLite, bind/release idempotency, restart visibility, lease expiry, durable-terminal reconciliation, and runner-loss reconciliation.
2. Run `pytest tests/stores/test_admission_store.py -q` and record the expected import/schema failure.
3. Add `SqlAdmissionReservation`, indexes, state constraints, and the Alembic revision after `zj8d9e0f1a2b`.
4. Implement `AdmissionStore.acquire`, `bind`, `release`, `release_by_child`, `reconcile_expired`, and `reconcile_host`. SQLite acquisition must begin with `BEGIN IMMEDIATE`; other databases use a write transaction/row locks. Reuse `wave_admission.admit_seat` for verdict vocabulary.
5. Re-run the focused tests until green, then Ruff the changed store/model/migration/test files.

## Task 2: Persist an explicit host admission ceiling

**Files:**

- Modify: `omnigent/host/identity.py`
- Modify: `omnigent/host/frames.py`
- Modify: `omnigent/host/connect.py`
- Modify: `omnigent/stores/host_store.py`
- Modify: `omnigent/server/routes/host_tunnel.py`
- Modify: `tests/host/test_identity.py`
- Modify: `tests/host/test_frames.py`
- Modify: `tests/stores/test_host_store.py`
- Modify: `tests/server/integration/test_host_tunnel_route.py`

1. Add failing tests for absent, positive, boolean/zero/negative config values; hello encode/decode; HostStore persistence; and reconnect reconciliation callback.
2. Run the four focused files and confirm the new assertions fail for missing fields.
3. Add `HostIdentity.max_concurrent_admissions`, load/validate `host.max_concurrent_admissions`, add the optional hello field, persist it in `hosts.max_concurrent_admissions`, and invoke `AdmissionStore.reconcile_host` after durable host registration.
4. Re-run focused tests and Ruff.

## Task 3: Add the authenticated server admission API

**Files:**

- Create: `omnigent/server/routes/admissions.py`
- Modify: `omnigent/server/app.py`
- Modify: `omnigent/server/routes/sessions/__init__.py`
- Modify: `omnigent/server/routes/sessions/routes_core.py`
- Create: `tests/server/routes/test_admissions.py`
- Modify: `tests/server/test_app.py`
- Modify: `openapi.json`

1. Add failing route tests for edit authority, server-derived actor facts, conflict payload, child bind validation, idempotent release, release-by-child, and persistence across app recreation.
2. Run the route tests and confirm 404/import failures.
3. Implement strict request/response models and the three endpoints. Construct one `AdmissionStore` in app setup, expose it on app state, mount its router, and pass it to the host tunnel for reconciliation.
4. Add startup expired/terminal reconciliation without releasing ambiguous live leases.
5. Regenerate OpenAPI with the repository script, then run the route/app tests and OpenAPI drift check.

## Task 4: Wire `sys_session_send`

**Files:**

- Create: `omnigent/runner/admission_client.py`
- Modify: `omnigent/runner/tool_dispatch.py`
- Modify: `omnigent/runner/app.py`
- Create: `tests/runner/test_admission_client.py`
- Modify: `tests/runner/test_wave_gate.py`
- Modify: `tests/runner/test_runner_dispatch.py`

1. Add failing tests that new-child and existing-child sends acquire before side effects, bind before the first message, release on every failure path, and schedule terminal release. Confirm the second simulated writer is refused by server response even after clearing the local wave registry.
2. Run the focused runner tests and observe expected failures.
3. Implement an async helper returning a typed reservation/refusal. Replace production local reserve/commit/release calls in both named and by-session-id paths. Retain the local gate only as a compatibility/test adapter; production dispatch fails closed without the server.
4. Schedule idempotent release from `_mark_subagent_terminal_and_wake`; log release failures for lease reconciliation.
5. Re-run focused tests and Ruff.

## Task 5: Wire `project_delegate` without duplicating governance

**Files:**

- Modify: `omnigent/runner/project_governance.py`
- Modify: `tests/runner/test_project_governance.py`
- Modify: `tests/server/routes/test_project_governance.py`

1. Add failing tests that governance reserve is followed by global acquire with the server-pinned family/account/scope/limit, bind happens in both systems before send, and create/bind/message failures release both reservations idempotently.
2. Run focused project tests and observe failure.
3. Use the shared admission client inside `execute_delegate`. Never reimplement scope/provider conflict logic in governance. Preserve its CAS and uncertain-launch recovery message.
4. Re-run focused tests and Ruff.

## Task 6: Exact review, verification, and source merge

**Files:**

- Update: `docs/superpowers/specs/2026-09-13-durable-global-admission-design.md` only if implementation evidence exposes a genuine design correction.
- Update after merge: `D:\Raven CLI\LANES.md`
- Update after merge: `D:\Raven CLI\BUILD-LEDGER.md`

1. Review `git diff 1091e9d9...HEAD` across correctness, security, maintainability, performance, and tests. Fix every concrete finding with focused RED/GREEN evidence.
2. Run fresh focused pytest for all changed areas, migration `heads` and upgrade-from-base tests, OpenAPI drift, Ruff, scoped Pyrefly, hot-file ratchet, orphan-kernel, and changed-test guard.
3. Commit the verified implementation. Confirm branch and worktree are clean.
4. Re-read fresh `LANES.md`; verify no active overlapping owner. Verify canonical branch/HEAD/clean state and rebase the feature branch only if canonical advanced safely.
5. Fast-forward merge with `git merge --ff-only codex/durable-global-admission-20260913` in `C:\FamiliarStudio-build`.
6. Re-run focused source gates on the merged canonical tree, confirm canonical and feature HEAD equality, and append exact source receipts to `LANES.md` and `BUILD-LEDGER.md` using `apply_patch`.
7. Do not build, install, restart, edit live config/store, push, or claim packaged/live delivery.
