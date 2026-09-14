# Project readiness implementation plan

Verified: 2026-09-13. User approved four outcomes and transferred lane ownership.

Goal: connect mission completion to observed artifact receipts, consume recovery
without replaying commands, expose work results, and measure a fixed scenario suite.

Execution: one agent, existing isolated worktree, focused RED/GREEN, self-review,
then fast-forward canonical source. No desktop restart, installation or live writes.
The existing installed/source SHA difference is intentional and stays documented.

## Contract and sequence

- [x] Mission gate: `mission_run(end_mission, receipts)` resolves server task/check
  identities through the runner client. Each assertion needs a succeeded artifact
  task, latest passing platform-observed check on its current attempt, same session,
  and current workspace bytes matching its observed SHA-256. No server, missing
  receipt, stale check, different workspace bytes or caller-supplied provenance
  refuses closure. Verify inside the mission log update lock; persist evidence IDs.
- [x] Recovery: runner-dispatched `task_recover` consumes the existing recovery
  queue scoped to its session. Only eligible artifact checks run; command criteria,
  unknown interruption and exhausted attempts require attention. No agent turn,
  shell command, delivery or external side effect is replayed. Existing task_check
  performs the observation and existing transitions close a passing result.
- [x] Results UI: mounted at `/results`, list durable tasks separately
  from schedules; load selected task checks and display evidence/provenance,
  terminal reason, recovery action, and link to its conversation. Handle loading,
  unavailable API, empty results and pagination. No automatic mutation from render.
- [x] Evaluation: fixed named production-path scenarios with recorded expected
  outcome, observed verdict, interventions, elapsed time, provider spend and its
  availability. Offline deterministic checks must be labelled as such, never model
  quality or real-project success. Unknown cost stays unknown, not zero.

Tests cover fabricated/stale/mismatched receipts, safe recovery and refusal,
duplicate recovery, real UI mounting and error/empty/success views. Final receipts
record commands, counts, commit, canonical merge and unchanged live process/build.
