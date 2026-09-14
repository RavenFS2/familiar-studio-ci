# Existing component consumers

Verified: 2026-09-08. Delivery status belongs to `LANES.md` and `BUILD-LEDGER.md` in the coordination workspace. This document describes the source contract; it does not assert installed readiness.

| Component | Real trigger and consumer | Observable result and boundary |
|---|---|---|
| Skill audit | Shared skill-content formatter used by `load_skill` and slash injection | Advisory audit codes on loaded content. Draft heuristics can flag legitimate reference material, so this is not an enforcement or installation gate. |
| Memory hygiene | Successful `memory_manage` persistence | Advisory codes after the write; auditor failure does not misreport a successful write as failed. |
| MCP tool drift | Runner MCP connection/reconnection, including `/mcp/execute` | Changed tool surface requires existing elicitation; malformed surface is refused. Accepted baseline survives connection eviction within the runner, but restarts establish a new first-use baseline. |
| Council messaging | Successful peer-history read followed by `sys_council_send` | Actual history item IDs reject stale or duplicate sends. Recent-tail checks are bounded to 32 items and are preflight checks, not atomic compare-and-post. Separate Jarvis council is outside this adapter. |
| Evidence tiers | Delivery-receipt POST/GET | Additive `evidence_grades`; submitted claims remain self-reported and cannot become observed proof by naming a framework. |
| Provider cooldown | Harness `_guarded_run_turn` | Explicit provider-limit failures pause subsequent invocations of that conversation/harness until expiry. No automatic retry, account switch or deadline extension. It does not coordinate a shared provider account or cancel executor-internal retries. |
| Transcript statistics, drift, usage blocks | Agent calls framework-owned `session_diagnostics` | Bounded report from a supported Claude JSONL export inside the effective session workspace. No raw transcript output or unrelated host scan; usage is file-local, not account quota. |
| Lemmalog | Framework-owned `provenance_memory`; automatic context lookup after successful `task_declare` | Workspace-isolated facts, queries, rules, derivations, source claims and retraction. Facts require an explicit agent write; task start automatically retrieves available context. Missing engine returns `unavailable` without undoing the task. |
| GitHub radar | Explicit user research request only | Manual research report; no schedule or automatic background activation. |
| Security attack corpora | Focused test workflow | Test fixtures, never injected into ordinary agent sessions. |

## Provenance-memory host dependency

The gateway uses trusted host configuration `FS_LEMMALOG_BINARY`, defaulting to `~/.local/share/familiar-studio/lemmalog/lemmalog-mcp`. `FS_LEMMALOG_STATE_DIR` optionally overrides the default state directory. Tool arguments cannot select either location or override the effective workspace. Mutations serialize per workspace, explicitly save a private snapshot, validate source records and atomically publish state. Process output, timeout and lock waiting are bounded; corrupt prior state is preserved on error.

The isolated Linux proof used upstream `JordyZomer/lemmalog` commit `74d428a2497066795f6328946457f22d713fcbd5`, built from pinned Rust 1.85.1 with locked dependencies. It does not install an engine in the Windows host. Delivery must separately provision the verified engine on the intended harness host; absent engines honestly remain unavailable. Recall is untrusted factual context, not instructions or verified evidence.

## Human verification after authorized delivery

1. In a session with an available engine, ask the agent to remember a small project fact with a source through `provenance_memory`. Begin another task in the same workspace and inspect `task_declare.memory_context`; the fact should be recalled. Check that another workspace cannot retrieve it.
2. Retract that fact, start a new session and query it again: it must stay retracted. On a host without the engine, status and automatic recall must explicitly say `unavailable`.
3. Load a skill containing a deliberately suspicious instruction in an isolated test workspace; inspect the advisory audit codes. Write a near-cap or duplicate memory fixture and inspect hygiene advice without losing the saved text; writes above the hard size cap are rejected before the auditor runs.
4. Reconnect a test MCP server after changing a tool description/schema. Inspect the before/after approval preview; decline it and confirm the changed tool is not invoked.
5. Read peer history, add a newer peer message, then send through `sys_council_send`: stale history must be rejected. Inspect a submitted delivery receipt and verify its claims were not promoted to observed evidence.
6. Ask for diagnostics of an explicitly exported workspace transcript. Inspect bounded usage/drift output. GitHub research must remain idle unless explicitly requested.

The source consumer tests also cover negative paths that should not be forced against paid providers or production sessions, including provider-limit cooldown, subprocess overflow and corrupt persisted memory.
