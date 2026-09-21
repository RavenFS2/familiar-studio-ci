# Acceptance observation hardening

Goal: do not attest failed or malformed shell execution as passed, and retain
useful diagnostics when acceptance produces a large log.

Scope: runner/acceptance_execution.py and tests/runner/test_acceptance_execution.py.
Source-only continuation from 2ca6fb64; no runtime changes or merge ownership.

- [x] Baseline: 20 focused tests pass.
- [x] RED via run_task_check: exit_code=False, error with exit 0, cleanup_failed;
  preserve not_evaluated and avoid spending the attempt budget.
- [x] RED: large stdout/stderr retain leading diagnostics and trailing summary,
  character counts, omitted count and digest; bounded recorded detail.
- [x] Implement, focused GREEN (44 tests), static checks and exact-diff self-review.
- [x] Shared stable artifact observation for acceptance and delivery: concurrent
  rewrite rejected; Windows path/descriptor ctime distinction covered.
- [x] Acceptance slice committed as c0651a60; source handoff recorded in LANES.md.
- [x] Lifecycle RED/GREEN: auto-closed failed Task no longer causes two extra
  repair turns on streaming/background paths; failed executed shell invalidates
  old checks, including a real write-then-exit-1 probe.
- [x] Combined Jarvis/acceptance/lifecycle/receipt/recovery gate: 244 passed.

The terminal repair finding initially belonged to the active specialization scope.
That owner subsequently merged 5323ad8a and released ownership. The lifecycle
methods were reserved before editing and fixed in this branch, based on the new
canon merged into this worktree. No canonical merge/build/restart was performed.
