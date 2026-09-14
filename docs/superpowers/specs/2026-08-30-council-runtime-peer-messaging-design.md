# Council runtime enablement + peer messaging (slice 2 design)

**Status:** Design only — no implementation authority; every Phase B
path requires an explicit ownership transfer in the coordination
workspace's `LANES.md` before the first edit.
**Date:** 2026-08-30
**Depends on:** the slice-1 council kernel
(`2026-08-30-coordinator-council-startup-protocol.md`).

## Problem

Slice 1 gives Familiar Studio a deterministic council kernel and a
chair-mediated operating procedure (`examples/fs-council/`): the chair
spawns co-coordinator seats as its *children*, blind proposals return
through the sub-agent inbox, and every stage receipt is validated by
`python -m omnigent.orchestration.checker`.

Chair mediation is correct for the startup protocol (the chair is
accountable for the decision record), but two runtime limitations
remain:

1. **Writes are child-only.** `_send_to_existing_session` in
   `omnigent/runner/tool_dispatch.py` rejects any
   `sys_session_send(session_id=...)` whose target is not a direct
   child (`session_out_of_tree`). Council seats cannot address each
   other; every exchange round-trips through the chair, which doubles
   latency per debate round and makes the chair a single point of
   context loss.
2. **No wake path for peers.** The runner's inbox machinery
   (`_SubagentWorkEntry` and friends in `omnigent/runner/app.py`) is
   keyed parent→child; the server-side notice injector
   (`_wake_parent_for_blocked_child` in
   `omnigent/server/routes/_sessions/orchestration.py`) delivers
   child→parent only.

## Goals

1. A council seat can send a bounded, typed message to a sibling seat
   in the same council (same `root_conversation_id`), without gaining
   any other write authority over that session.
2. Peer exchanges are policy-bounded (per-turn and per-debate caps) so
   two seats cannot wake-loop each other forever.
3. Every peer message is attributable in both transcripts and carries
   the council context (protocol id, stage, round).
4. Chair mediation remains the default; peer messaging is an explicit
   spec grant, off unless declared.

## Non-goals

- No free-form cross-tree messaging: targets stay within one spawn
  tree (`root_conversation_id` equality), never across projects.
- No change to `sys_session_send` semantics — its child-only invariant
  stays intact and auditable.
- No UI work in this slice (the tree-only subagent graph and
  `MAX_TREE_DEPTH = 3` in `web/src/hooks/useChildSessions.ts` are a
  later slice).
- No provider routing/cooldown (FS-OMNI-09's design owns that).

## Design

### Phase A — already shipped (slice 1, no frozen paths)

Chair-mediated council: children + inbox + checker. This is the
fallback whenever the Phase B grant is absent, and the only mode the
startup protocol itself requires.

### Phase B — `sys_council_send` (new tool, explicit grant)

- **New spec flag.** `council_messaging: bool = False` on `AgentSpec`
  (parsed in `omnigent/spec/parser.py`, validated in
  `omnigent/spec/validator.py`, typed in `omnigent/spec/types.py`).
  Only a parent that itself declares the flag can pass it to the
  sub-agents it spawns for council seats.
- **New tool module** `omnigent/tools/builtins/council.py` (new file):
  `sys_council_send(target_session_id, round_index, stance?, input)`.
  Schema mirrors `SysSessionSendTool`; the tool is registered in
  `omnigent/tools/manager.py::_register_sub_agent_tools` only when the
  spec grants `council_messaging`.
- **Dispatch predicate** in `omnigent/runner/tool_dispatch.py`: target
  must (a) share the caller's `root_conversation_id` (already carried
  by `RunnerSessionInitSnapshot.root_session_id`), (b) not be the
  caller, (c) be alive and not closed. Everything else is rejected
  with a typed `council_target_out_of_tree` / `council_target_closed`
  error. The existing child-only branch of `sys_session_send` is not
  touched.
- **Delivery** reuses the proven synthetic-event path: a generalized
  `_wake_session_with_notice(target_id, source_id, notice)` extracted
  from `_wake_parent_for_blocked_child` in
  `omnigent/server/routes/_sessions/orchestration.py`, posting a
  `[Council message from <seat>]` user-role event through
  `POST /v1/sessions/{id}/events` (idle-vs-busy coalescing already
  handled there). Runner-side, a peer message gets its own entry kind
  (`relation: "peer"`) next to `_SubagentWorkEntry` in
  `omnigent/runner/app.py` so inbox notices read correctly.
- **Bounds policy** `council_exchange_bounds` in
  `omnigent/policies/builtins/orchestration.py`: per-turn cap on
  `sys_council_send` (default 3) plus a per-session total cap
  (default 24), stateful via the existing `reset_turn` pattern
  (`spawn_bounds` precedent). Registered in `POLICY_REGISTRY`.
- **Native allowlists.** The tool name must be added to
  `_ROUTED_SPAWN_ALLOWED_TOOLS` in
  `omnigent/runner/native/orchestration.py` and the per-harness bridge
  allowlists, or native workers are denied it outright.

### Receipts

Every accepted peer send appends one line to the caller's own council
receipt file (the skill's `.fs-council/` convention); the debate
evaluator from slice 1 already rejects transcripts whose rebuttals
reference unknown proposals, so a forged/undelivered exchange cannot
enter a valid decision record.

## Exact path → current owner map (transfer gates)

| Path | Owner today | Needed |
|---|---|---|
| `omnigent/spec/{types,parser,validator}.py` | unclaimed | claim in a new lane row |
| `omnigent/tools/builtins/council.py` (new) | — | claim |
| `omnigent/tools/manager.py` + its test | **FS-OMNI-05B** (stopped, paths still held) | release or explicit transfer |
| `omnigent/runner/tool_dispatch.py` | unclaimed, but runner scope broadly frozen under **FS-OMNI-06** | explicit release of the dispatch slice |
| `omnigent/runner/app.py` (inbox slices) | frozen under **FS-OMNI-06**; other slices transferred to FS-CURRENT-TURN-AUTH-08 | explicit release of the inbox slice only |
| `omnigent/server/routes/_sessions/orchestration.py` (`_wake_parent_for_blocked_child`) | unclaimed (helpers.py/routes_core belong to FS-SESSION-LIVENESS-01) | claim the single-function slice |
| `omnigent/policies/builtins/orchestration.py` + test | unclaimed | claim |
| `omnigent/runner/native/orchestration.py` (allowlist constant) | overlaps **FS-STABILITY-01** (PR #20 open) | wait for merge or transfer of the one-constant slice |

Implementation must not begin while any row above is unresolved;
stop-before-edit applies per path, and each phase lands as its own
bounded TDD lane with an independent different-vendor review.

## Verification strategy

1. Unit: dispatch predicate matrix (same-root sibling OK; parent,
   grandchild in another subtree, cross-root, self, closed target all
   rejected with typed errors).
2. Policy: `council_exchange_bounds` cap/reset/exhaustion tests in the
   existing three-layer policy-test pattern.
3. Integration: two fake-harness sessions
   (`tests/_fixtures/runner_test_harness.py` pattern) exchanging one
   bounded round; wake notice lands as one synthetic event; no
   duplicate delivery after a runner restart.
4. Adversarial: ping-pong loop hits the cap and fails closed; a seat
   without the grant never sees the tool in its schema.
