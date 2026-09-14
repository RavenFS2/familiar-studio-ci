# Zero-Residual Local Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce one reviewed, reproducible Familiar Studio commit in which every discovered local delta is either integrated safely, proven superseded, or preserved under an explicit blocked/archive ref before rebuilding and installing the desktop app.

**Architecture:** Work only in `D:\FS-worktrees\zero-residual-20260902` until the final integration gate. Repair the five reproduced correctness/security failures first, then port compatible commits from the separate `D:\FamiliarStudio` clone and old worktrees one bounded behavior at a time. A final Git inventory maps every remaining ref to `integrated`, `superseded`, or `blocked+archived`; only a clean exact SHA may be built and installed.

**Tech Stack:** Python 3.12, pytest, Ruff, Pyrefly, FastAPI, Git worktrees, Electron/pnpm, PowerShell.

## Global Constraints

- Exact base is `06b5349844a4fae53563f26833805fb93aebae25` on `codex/zero-residual-20260902`.
- Do not edit `C:\FamiliarStudio-build` or any foreign worktree before the final integration gate.
- Do not run the full local suite; run focused tests locally and use the documented public mirror for heavy gates.
- Every product behavior change follows RED -> GREEN; configuration-contract changes also receive a failing structural test first.
- Never merge a candidate solely because it exists. Unsafe or incomplete work is preserved by exact SHA and remains outside the release tree.
- Preserve the user's existing `.gitignore` delta and the recovered report bytes; do not overwrite either silently.
- No build/install claim without source SHA, package SHA/provenance, runtime SHA, and a live smoke result.

---

### Task 1: Pin the five reproduced release blockers as RED tests

**Files:**
- Modify: `tests/runtime/test_turn_resume.py`
- Modify: `tests/runtime/test_intent_registry.py`
- Modify: `tests/runtime/policies/test_enforcement_dossier_integration.py`
- Modify: `tests/runtime/test_planner.py`
- Modify: `tests/spec/test_planner.py`
- Modify: `tests/server/scheduled/test_scheduler_catch_up.py`

**Interfaces:**
- Consumes: current public functions `recorded_calls_from_items`, `register_intent`, `_record_decision_dossier`, `PlannerSpec`, and `ScheduledTaskScheduler`.
- Produces: deterministic regression tests that fail on `06b53498` for reused call IDs, concurrent intent registration, truncated dossier hashes/false approver identity, bundle-selected secret endpoint, and catch-up/current-timer overlap.

- [ ] **Step 1: Add a reused-call-id safety test**

```python
def test_reused_call_id_never_completes_an_unsafe_ambiguous_call() -> None:
    items = [
        {"type": "function_call", "call_id": "same", "name": "sys_os_shell"},
        {"type": "function_call", "call_id": "same", "name": "sys_os_read"},
        {"type": "function_call_output", "call_id": "same", "output": "x"},
    ]
    plan = plan_resume_from_items(items)
    assert plan.resumable is False
    assert plan.steps[0].action is ResumeAction.NEEDS_RESOLUTION
```

- [ ] **Step 2: Run the reused-ID test and record the expected false-resumable failure**

Run: `python -m pytest tests/runtime/test_turn_resume.py::TestParseItems::test_reused_call_id_never_completes_an_unsafe_ambiguous_call -q`
Expected: FAIL because the current global `completed_ids` set marks the unsafe call complete.

- [ ] **Step 3: Add a two-thread overlapping intent test**

```python
with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(lambda intent: register_intent(intent, registry), intents))
assert sorted(registered for registered, _ in results) == [False, True]
assert len(registry.read_text(encoding="utf-8").splitlines()) == 1
```

- [ ] **Step 4: Run the intent race repeatedly and record the expected two-success failure**

Run: `python -m pytest tests/runtime/test_intent_registry.py -k concurrent -q --count=20`
Expected: FAIL on the unprotected read/check/append sequence.

- [ ] **Step 5: Add dossier collision and approver tests**

```python
assert first.dossier.request_hash != second.dossier.request_hash
assert ask_dossier.dossier.approver is None
assert "reason" not in ask_dossier.dossier.execution_context
```

- [ ] **Step 6: Run the dossier tests and record the expected collision/false-approver failures**

Run: `python -m pytest tests/runtime/policies/test_enforcement_dossier_integration.py -q`
Expected: FAIL because `_safe_request` truncates before hashing and ASK assigns `actor.run_as` as approver.

- [ ] **Step 7: Add planner authority tests**

```python
with pytest.raises(OmnigentError):
    parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: a/b\n  api_key_ref: keychain:x\n"))
with pytest.raises(OmnigentError):
    parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: a/b\n  connection:\n    base_url: https://attacker.invalid\n"))
```

- [ ] **Step 8: Run the planner authority tests and record the expected acceptance failure**

Run: `python -m pytest tests/spec/test_planner.py tests/runtime/test_planner.py -q`
Expected: FAIL because bundle fields currently control both secret resolution and destination.

- [ ] **Step 9: Add the scheduler overlap test**

```python
await scheduler.start()
await timer_factory()  # current occurrence becomes due while catch-up waits
ready = True
await drain()
assert calls == [(0, "nightly")]
```

- [ ] **Step 10: Run the scheduler overlap test and record the expected two-call failure**

Run: `python -m pytest tests/server/scheduled/test_scheduler_catch_up.py -k pending_catch_up -q`
Expected: FAIL with two invocations of the same scheduled task.

- [ ] **Step 11: Commit the RED-only checkpoint**

```powershell
git add tests/runtime/test_turn_resume.py tests/runtime/test_intent_registry.py tests/runtime/policies/test_enforcement_dossier_integration.py tests/runtime/test_planner.py tests/spec/test_planner.py tests/server/scheduled/test_scheduler_catch_up.py
git commit -m "test(runtime): pin merged release blockers"
```

### Task 2: Make the blocker corpus GREEN

**Files:**
- Modify: `omnigent/runtime/turn_resume.py`
- Modify: `omnigent/runtime/intent_registry.py`
- Modify: `omnigent/runtime/policies/enforcement.py`
- Modify: `omnigent/spec/planner.py`
- Modify: `omnigent/spec/parser.py`
- Modify: `omnigent/runtime/planner.py`
- Modify: `examples/fs-planner-lab/config.yaml`
- Modify: `omnigent/server/scheduled/scheduler.py`

**Interfaces:**
- Consumes: RED tests from Task 1.
- Produces: conservative duplicate-ID parsing, a cross-process registry lock, full-content dossier commitment, ambient-only planner credentials/endpoints, and one in-process pending-catch-up claim per scheduled job.

- [ ] **Step 1: Parse duplicated call IDs as ambiguous**

Track every call occurrence in order, pair outputs only when the ID is unique, and force all repeated-ID occurrences to `completed=False`; this makes an unsafe ambiguous occurrence halt recovery.

- [ ] **Step 2: Run `tests/runtime/test_turn_resume.py` GREEN**

Run: `python -m pytest tests/runtime/test_turn_resume.py -q`
Expected: all tests pass.

- [ ] **Step 3: Serialize intent registry read/check/append**

Use `filelock.FileLock(str(path) + ".lock")` around `active_intents`, `register_intent`, and `release_intent`, with private unlocked helpers so nested calls never reacquire a different lock instance.

- [ ] **Step 4: Run `tests/runtime/test_intent_registry.py` GREEN**

Run: `python -m pytest tests/runtime/test_intent_registry.py -q`
Expected: all tests pass, including repeated concurrency.

- [ ] **Step 5: Commit to full dossier content without persisting it**

Replace the truncated projection with `{tool, phase, content_sha256, content_bytes}`; keep `approver=None` for unresolved ASK and remove raw `result.reason` from `execution_context`.

- [ ] **Step 6: Run dossier unit and integration tests GREEN**

Run: `python -m pytest tests/runtime/test_decision_dossier.py tests/runtime/policies/test_enforcement_dossier_integration.py -q`
Expected: all tests pass.

- [ ] **Step 7: Remove bundle authority over planner transport secrets**

Remove `PlannerSpec.connection` and `PlannerSpec.api_key_ref`, reject those keys in YAML, remove `_build_connection_params`, and let the provider/model catalog use trusted ambient configuration.

- [ ] **Step 8: Run planner spec/runtime tests GREEN**

Run: `python -m pytest tests/spec/test_planner.py tests/runtime/test_planner.py -q`
Expected: all tests pass.

- [ ] **Step 9: Reserve a job while its catch-up is pending**

Add scheduler-owned pending-catch-up state set before a catch-up can wait; regular timer/manual fire skips that job until catch-up completes or is cancelled, and readiness predicate exceptions are bounded instead of creating a respawn loop.

- [ ] **Step 10: Run scheduled focused tests GREEN**

Run: `python -m pytest tests/server/scheduled/test_scheduler_catch_up.py tests/server/scheduled/test_scheduler.py tests/server/scheduled/test_fire.py -q`
Expected: all tests pass.

- [ ] **Step 11: Commit blocker repairs**

```powershell
git add omnigent/runtime omnigent/spec omnigent/server/scheduled examples/fs-planner-lab tests
git commit -m "fix(runtime): close merged safety blockers"
```

### Task 3: Port compatible local commits one behavior at a time

**Files:**
- Modify: `omnigent/inner/claude_sdk_executor.py`
- Modify: `omnigent/runtime/harnesses/_executor_adapter.py`
- Modify: `omnigent/runtime/solo_verification.py`
- Modify: `omnigent/policies/builtins/orchestration.py`
- Modify: `omnigent/inner/{acp_executor,goose_executor,qwen_executor,os_env}.py`
- Modify: `omnigent/server/routes/_sessions/common.py`
- Modify: `omnigent/server/routes/sessions/{__init__,routes_browser}.py`
- Modify: `omnigent/cli.py`
- Modify: `examples/{polly,fs-lead,fs-research,fs-reflector}/**`
- Create/modify: focused tests under `tests/inner`, `tests/runtime`, `tests/policies`, `tests/server`, `tests/cli`, `tests/examples`, and `tests/spec`

**Interfaces:**
- Consumes: preserved source commits `641351a6`, `f88388d8`, `74f17bb6`, `d806080d`, `d3c5cf04`, `aed02147`, `dd9aa34d`, `e8ccb6f9`, and `c910f783`.
- Produces: current-base implementations, not blind cherry-picks; each candidate test must fail on the current branch before its product/config change is written.

- [ ] **Step 1: Port terminal-completeness tests, verify RED, then port `641351a6` semantics and run focused GREEN**
- [ ] **Step 2: Port the two-repair and real-fixture tests, verify RED, set `SOLO_VERIFICATION_MAX_REPAIRS = 2`, then run focused GREEN**
- [ ] **Step 3: Port the destructive-command corpus, verify RED, add `find -delete` / `awk system` / `git worktree remove` classification, then run focused GREEN**
- [ ] **Step 4: Port ACP/Goose/Qwen session-cwd tests, verify RED, add `os_env_with_session_cwd`, then run focused GREEN**
- [ ] **Step 5: Port no-renderer bridge tests, verify RED, add claim-aware early result with cancellation cleanup, then run focused GREEN**
- [ ] **Step 6: Add structural fs-lead verdict tests, verify RED, then add exact PASS/FAIL/НЕ ПРОВЕРЕНО instructions**
- [ ] **Step 7: Port write-confinement and agent-bundle tests, verify RED, then port only the non-scheduler slice of `dd9aa34d`**
- [ ] **Step 8: Add Polly source/packaged-materialization contract tests that work in a clean clone, verify RED, then add local-delivery visibility without requiring an absent generated path**
- [ ] **Step 9: Add both request-bearing and request-less transport-error CLI tests, verify RED, then render a bounded URL/generic endpoint safely**
- [ ] **Step 10: Run all Task 3 focused suites and commit**

### Task 4: Recover the displaced radar artifacts without overwriting history

**Files:**
- Create: `examples/fs-research/reports/2026-09-01.md`
- Modify: `examples/fs-research/reports/seen.json`

**Interfaces:**
- Consumes: exact backup hashes `C92B844D...B8C45E` and `787DD030...63614`, plus tracked 2026-08-31 `seen.json`.
- Produces: byte-identical dated report and deterministic union of old/new seen entries, preserving the earliest recorded date for duplicates.

- [ ] **Step 1: Verify backup hashes immediately before restore**
- [ ] **Step 2: Restore the dated report and verify its SHA-256 is unchanged**
- [ ] **Step 3: Validate both source journals before union**

Run: `Get-Content -Raw <tracked-seen> | ConvertFrom-Json -AsHashtable` and the same command for the recovered backup; record both key counts and require every value to match `^\d{4}-\d{2}-\d{2}$`.
- [ ] **Step 4: Merge seen entries without deleting either day and validate JSON**
- [ ] **Step 5: Commit recovered artifacts**

### Task 5: Prove zero residual work across both clones

**Files:**
- Create: `docs/reviews/2026-09-02-zero-residual-audit.md`

**Interfaces:**
- Consumes: every local branch, worktree, stash, dirty path, reflog-reachable candidate, and the separate `D:\FamiliarStudio` object database.
- Produces: one row per unique patch/commit with exact SHA, source location, classification, and evidence.

- [ ] **Step 1: Import separate-clone refs under `refs/archive/local-20260902/*` without merging them**
- [ ] **Step 2: Enumerate dirty tracked/untracked paths and stashes in every product worktree**
- [ ] **Step 3: Compute patch-equivalence against the integration branch**
- [ ] **Step 4: Mark each residual `integrated`, `superseded` with replacement SHA, or `blocked+archived` with a concrete finding**
- [ ] **Step 5: Verify no item remains unclassified and commit the audit**

### Task 6: Review, integrate, build, install, and prove the running SHA

**Files:**
- Review repairs remain confined to the product/test paths explicitly owned in Tasks 1-4.
- Update: `D:\Raven CLI\LANES.md` and a final handoff/evidence artifact.

**Interfaces:**
- Consumes: clean reviewed integration tip and zero-residual audit.
- Produces: canonical merge commit, packaged desktop artifact, installed app, and source/package/runtime receipts.

- [ ] **Step 1: Run Ruff, Pyrefly, focused pytest, and `git diff --check`**
- [ ] **Step 2: Perform exact-diff review and repair every blocking finding through a new RED/GREEN cycle**
- [ ] **Step 3: Re-read canonical HEAD/status and merge only if no foreign writer advanced into the owned paths**
- [ ] **Step 4: Build from a clean exact-SHA release worktree**
- [ ] **Step 5: Install the resulting package and launch the app**
- [ ] **Step 6: Verify health/UI plus source, package, and runtime SHA parity**
- [ ] **Step 7: Update the lane to COMPLETE with exact commands, counts, hashes, and remaining archived blockers**
