# Freebuff CLI adapter implementation plan

> **For agentic workers:** Use superpowers:subagent-driven-development task by task.

Проверено: 2026-09-08.

**Goal:** Run the user's free Freebuff CLI as an FS worker, without a paid API key.

**Architecture:** An ACP stdio facade launches the stock Linux TUI through tmux. Each turn uses a fresh chat and a correlated persisted answer; ACP conversation context is explicitly replayed. The existing configurable ACP harness loads this standalone adapter, so desktop core routing does not change.

**Tech Stack:** Python standard library, Ubuntu-24.04, tmux, stock freebuff 0.0.171.

**Spec:** User approval in FS-FREE-WORKERS-20260908 in D:/Raven CLI/LANES.md: native free CLI, no paid API fallback, launch and live validation authorized.

## Constraints

- Freebuff owns its internal tools and login. The adapter verifies the selected GLM 5.3 Flash label; it does not claim FS tool-policy interception or independence from other GLM workers.
- Only trusted, isolated worker workspaces; no API credentials, paid SDK, automatic top-up, or altered vendor access rules.
- Native Linux CLI only. Unique tmux sessions and paste buffers; exclusive account lock covers the vendor's single active slot and basename chat storage.
- Reuse only a still-valid receipt of a witnessed daily-free admission, matching the model and conservative expiry. No general trust of an already-open editor.
- A sent prompt is not completion. Require new chat, matching user nonce, fresh successful state and terminal completion; fail closed on ambiguity, timeout, cancellation, or authentication errors.
- No changes to governance/cloud lanes or existing core harness files.

## Task 1: native driver and provenance reader (freebuff_research)

Files: omnigent/freebuff_native.py, tests/test_freebuff_native.py.
Interface: NativeFreebuff(cwd: Path, timeout: float=600); async run(prompt)->str; cancel(); close().

- [x] Write failing tests for stale/partial output, correlated completion, cancellation and cleanup.
- [x] Implement bounded tmux execution and reader.
- [x] Run focused tests and report RED/GREEN evidence.

## Task 2: ACP facade and deployment configuration (root)

Files: omnigent/freebuff_acp.py, tests/test_freebuff_acp.py, pyproject.toml console entrypoint; external omni bundle and bounded deployment receipts.

- [x] Test initialize/new/prompt/update, session isolation, cancellation, unsupported content/MCP/model and driver failures.
- [x] Implement concurrent input/cancel handling with one active turn per session, bounded transcript replay and sanitized errors.
- [ ] Install native free CLI, confirm login without exposing credentials, deploy versioned adapter through configurable acp:freebuff.

## Task 3: independent review and actual delivery

- [ ] Independent read-only review of exact diff and acceptance contract; fix blockers and repeat relevant checks.
- [ ] Focused pytest, Ruff, git diff --check and staged pre-commit gates.
- [ ] Real synthetic native and FS dispatch; record actual response, host, adapter SHA and remaining upstream/auth blockers.
- [ ] Commit product changes; record exact SHA and activation in LANES.md and BUILD-LEDGER.md. Canonical integration only under available ownership.
# Stability continuation, 2026-09-08

Owner: root, user requested improved Freebuff stability; original deploy/live
authorization remains. Source base3c087763; canonical2d2f7c63. Scope only these
standalone adapter files/tests and evidence; no paid API or core routing changes.

Stock GLM streams sometimes end with finishReason unknown and no usage. Native
CLI exhausts its own three recovery steps even after final-looking text. Keep
that error as failure, never accept a marker in a partial answer as completion.

Add one bounded same-chat continuation after a stable stream-error snapshot and
idle editor, retaining stock previousRun/tool history. No original task replay.
Only admit no-tool/completed-read_files histories; mutating, unknown, pending or
malformed tool state returns PARTIAL_EXECUTION without automatic continuation.
Both the UI blocks and SDK mainAgentState history must agree on completed
read_files call/result IDs. Hidden/child agents, compaction markers, missing
original request anchors, unknown history and unmatched calls all forbid resume.
Recheck free admission after backoff; expiry, cancellation and authentication
never trigger retry/purchase. Require exact ordered request nonces, a changed
run-state and a successful latest response. Existing overall600s deadline holds.

Gates: failing regression → focused Windows/Linux tests → independent exact diff
review → versioned host install → synthetic multi-turn and recovery evidence.
Recovery cannot guarantee vendor uptime or exactly-once model behavior; it only
avoids adapter replay of a task with observed side effects.
