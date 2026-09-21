# Trusted worker lifecycle and delivery

Verified: 2026-09-13. Owner and delivery status: `D:\Raven CLI\LANES.md`,
lane FS-TRUSTED-WORKER-LIFECYCLE-20260913.

The user authorized repairs and canonical merge, explicitly forbidding subagents.
Implement sequentially with failing consumer regressions before code changes.
No installed runtime, active project, credentials, build or release mutations.

## Contracts and sequence

1. Runner admission: every worker turn must resolve authoritative capabilities
   before harness execution, including non-native workers without a spec.
   Missing dependency must refuse execution and allow a later retry. Exercise
   background and direct streaming routes in `tests/runner`.
2. Durable task identity: declaration, mutation and closure must belong to the
   worker conversation. Inspect runner task transport and session projections;
   repair mismatches with route-level tests, without rewriting historical data.
3. Delivery: requester reports cannot alone grant READY_FOR_HUMAN_MERGE.
   Reuse authoritative task-check validation from mission closure; verify current
   attempt, conversation, artifact hash, independent review and target binding.
   Cover positive, forged/stale evidence, missing dependency and legacy receipts.
4. Operational truth: report uncovered active sessions and platform verification
   honestly from durable records. Preserve distinction between observed artifact
   existence and functional acceptance. Test the production consumer.
5. Maintainability: extract touched runner logic into focused modules with real
   callers and enforce the hot-file and reachability ratchets. Do not activate
   unused experimental modules merely to improve reachability numbers.
6. Installation: README and package metadata describe the Windows Familiar Studio
   fork and port 16767, preserve necessary internal compatibility identifiers and
   upstream attribution, and clearly state local trust boundaries.

## Verification and integration

Use the existing Windows test environment with this worktree as import root.
Run focused affected suites, ruff/format/type checks and repository hooks;
document any independently reproduced baseline failures. Self-review exact diff;
no independent-review claim. Re-read lanes and canonical HEAD, rebase if needed,
then fast-forward canonical and record exact SHA, commands/counts and remaining
package/live verification in LANES and BUILD-LEDGER. No full local suite.
