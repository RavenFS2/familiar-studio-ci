# Universal orchestration on omnigent — v2 port addendum

**Status:** Approved-design addendum; supersedes the named sections of
the 2026-08-03 original where they conflict.
**Date:** 2026-08-30
**Amends:** `2026-08-03-universal-multimodel-team-orchestration-design.md`
(coordination workspace; written for the pre-omnigent .NET platform and
kept immutable there).
**Evidence base:** merged PR #35 (council kernel + startup protocol +
checker + `examples/fs-council`), merged PR #36 (peer-send admission
kernel), and the first live cross-vendor council run
(`lanes/evidence/FS-COUNCIL-DOGFOOD-01/**`, chair decision v2 —
5 seats, 4 provider families, unanimous `amend`, every stage receipt
checker-validated).

The original design's core survived contact with implementation and a
live council intact: deterministic control plane, blind first pass,
preserved dissent, cross-family diversity, the restraint ladder, and
fail-closed everything. This addendum does not restate those. It fixes
what the original could not know: the platform it now runs on, the
model roster that died under it, the security chapter it was missing,
and the order its heavier chapters can realistically land in.

## 1. Entity map: .NET design → omnigent reality

| 2026-08-03 concept | omnigent counterpart | State |
|---|---|---|
| `ProjectRecord` (lifetime/isolation root) | `Project` entity (`omnigent/entities/project.py`) — owner-private session container; `config` blob is the unclaimed slot for protocol state | exists |
| `TeamRun` (one bounded execution) | a root session's spawn tree (`Conversation.root_conversation_id`) | exists |
| Project agent (durable identity) | agent bundle (`AgentSpec`) + the conversation it binds; no cross-project reuse is enforced by bundle-per-project convention, not yet by schema | partial |
| `TeamPlanEnvelope` / work items / DAG | `TeamBlueprint` (pure kernel, PR #35); durable store/DAG execution is future work | kernel only |
| Councils as graph nodes | `council.py` records + `startup_chain` joins (PR #35); live seats are today child sessions of the chair | kernel + mediated runtime |
| Task-profile grants / `CapabilityBroker` | spec `guardrails.policies` + runner policy gate (`omnigent/policies/**`, `runner/policy.py`) | exists |
| Agent/write-scope leases | none yet; blueprint's one-writer-per-scope is compile-checked, not runtime-leased | gap |
| Typed route binding / model resolution receipt | FS-OMNI-09 design (provider routing/cooldown) — separate lane, unimplemented | gap |
| Memory / context receipts / rehydrate | agent-memory work in flight on a parallel lane; context thresholds unimplemented | gap |
| Agents page / Team Run drawer | web Subagents panel (tree-only, `MAX_TREE_DEPTH = 3`) — no council/blueprint surfaces yet | gap |

## 2. Section map: what is LIVE today

- **Team Creation Protocol** — the state machine covers the full
  11-step lifecycle (including `worker_provision`, `run`, `archive`
  and both user gates); steps 1–8 (fingerprint → bootstrap council →
  blind assess → debate → blueprint → preview) are additionally LIVE as
  pure kernels + the `python -m omnigent.orchestration.checker` gate
  (five kinds incl. `startup_chain`, which enforces the inter-stage
  joins the original left to discipline) and the `examples/fs-council`
  chair bundle. Proven end-to-end by the dogfood run, including the
  machine-refused `worker_provision` without a user gate.
- **Governance sizing** — LIVE: solo 1+0, advisory 1+1 (max 2+2),
  orchestrated 2+2 (max 3+3), derived by `task_fingerprint`, enforced
  by `startup_chain`. The original's council-size prose is superseded
  by this kernel as the single source.
- **Blind-review mechanics** — the original required blindness but
  gave no mechanism. LIVE mechanism: exactly one round-1 proposal per
  seat, empty `declared_inputs`, referenced round-≥2 rebuttals, every
  non-chair seat must state a final stance, dissent erasure and
  unresolved cross-family objection are INVALID outcomes.
- **Peer-send admission** — LIVE as a pure kernel (PR #36): same-tree
  + liveness both ways + strict typing + anti-ping-pong ledger.
  Wiring is FS-COORD-COUNCIL-03 (approved, waiting on path releases).

## 3. NEW chapter: council communication security

The original specifies council *decisions* but not council
*communication*. The live council found the gap experimentally: a
same-tree + user-role event channel lets a prompt-injected seat drive
workers and the chair with user-authority messages — privilege
escalation, not plumbing. The binding contract (chair decision v2,
four-family council, dissents preserved):

1. **Roster is server truth.** A council seat at send time is a
   session carrying server-reserved create-time labels
   (`omnigent.council.seat`, `omnigent.council.id`) that clients can
   neither seed nor PATCH; caller and target must carry MATCHING
   labels, and dispatch fails closed on missing, mismatched, or
   unloadable labels. A spec flag (`council_messaging: true`) means
   only "may stamp seats it creates" — never "is a seat". Same-tree
   stays necessary, never sufficient. The chair is not a legal peer
   target; workers are never stamped.
2. **Blind round is a server-side stage.** Caller-supplied
   `round_index` is audit metadata, not a gate. Peer sends are denied
   until the chair advances a server-side stage label to `debate`
   after collecting all blind proposals.
3. **Delivery**: asynchronous enqueue-and-ack over the existing
   persisted session-event transport; JSON-escaped envelope with
   dispatch-authored attribution from the caller snapshot id; no human
   `created_by`; busy targets are denied (no coalescing into a live
   turn); a receiver-side framework instruction demotes peer content
   to untrusted input as defense in depth, never as the boundary.
4. **Bounds**: `CouncilSendPolicy` is the sole bounds surface;
   configuration may only tighten; the kernel ceilings (3/turn,
   24/session, 16k chars) MUST be clamped in the wiring slice so no
   policy or spec can raise them (PR #36's `_is_valid_policy` today
   only requires positive caps — the clamp is a slice-03 obligation).
   Cap exhaustion is a typed tool error to the caller, never a run
   failure.
5. **No authority widening**: no static additions to routed-spawn or
   per-harness allowlist constants; native advertisement flows only
   through relay ∩ ToolManager; an emitted-but-unadvertised tool name
   is denied at dispatch; no exactly-once delivery claim until a
   server-side CAS/outbox slice exists.

Recorded dissents that future slices must not silently drop:
transcript-derived vs label-derived session-cap storage (lead-codex);
the explicit v1 non-claim of exactly-once (arch-grok-sec); a pure
kernel-side `CouncilRoster` as a cleaner membership home (arch-grok).

## 4. Model policy: capability → catalog, never names

The original's model tables (GPT 5.6 Sol/Terra/Luna, "Gemini CLI") are
dead: as of 2026-08-30 the standalone Gemini CLI refuses individual
accounts (`IneligibleTierError`) and the Google family is reached
through Antigravity (`agy`). The repository meanwhile enforces a
no-hardcoded-models lint and a single harness-truth source for model
surfaces.

Superseding rule: blueprints and policies express **capabilities**
(`lead.strategy`, `coding.primary`, `review.adversarial`,
`research.fast`, `audit.final`) with provider-family preferences and
effort ceilings; a deterministic resolver binds them to the live
harness catalog at dispatch time and emits a resolution receipt
(FS-OMNI-09's contract — unimplemented; the resolver MUST bind and
WILL emit that receipt once that lane lands). No document, spec, or
blueprint may name a
concrete model id as policy. Of the original's hard-deny list, the
forbidden efforts (`max`/`ultra`/`ultracode`) are already enforced by
the blueprint kernel; the ban on provider-native subagents/agent-teams
stands unchanged as policy but is NOT yet a compile rule anywhere in
merged code (the live platform still prefers native subagents in its
spawn path) — a future blueprint-kernel rule, not an existing one.

## 5. Scale honesty on one host

The original's 102-agent Balanced Game Swarm is an aspirational sizing
exercise, not a v1 target, and should be read strictly through its own
caveat that roster size is never a quality metric. Current reality on
the single Windows/WSL host: the design's own 24-process CLI cap, two
global Claude turns, and a WSL guest whose stability is an open
operational lane. Near-term ceilings that hold today: governance per
project per the fingerprint kernel (≤3+3), single-digit concurrent CLI
turns, and the adaptive ranges (Governance 4→9, Discovery 6→24+, …)
retained as *ranges* with every step beyond the fingerprint-derived
core requiring a blueprint rationale. The 102-seat table moves to an
appendix-grade illustration until a multi-host or cloud execution
substrate exists.

## 6. Dependency-gated sequencing for the heavy chapters

- **Quota Governor / fairness scheduler** — starts only after durable
  provider-limit accounting exists (FS-PROVIDER-COOLDOWN-01 substrate;
  FS-OMNI-09 phases A–B). Until then, `Unknown ≠ unlimited` is policy
  discipline, not code.
- **Context thresholds (60/75/85%) and rehydrate** — start only after
  session liveness is truthful (the stale list/detail/WS defect has
  its own lane); rehydrating on lying liveness data would rotate
  healthy generations.
- **Durable blueprint/receipt store + council UI** — after the shared
  persistence and `server/app.py` router paths free (currently owned
  by the cloud-workflow lane family); until then receipts live as
  checker-validated files, which the dogfood run proved sufficient
  for correctness, not for UX.
- **Peer messaging wiring** — FS-COORD-COUNCIL-03, approved, starts
  on the contested-path releases.

## 7. Explicit supersessions

1. The slice-2 design doc's dispatch predicate — the chair record's
   phrase: "same-tree + spec grant" (shared root, not-self, alive,
   plus the `council_messaging` grant) → superseded by §3 (roster
   labels; same-tree necessary, not sufficient).
2. The original's council-size prose → superseded by the
   `task_fingerprint` governance core as the single machine source.
3. The original's named-model policy tables → superseded by §4.
4. The original's "Balanced Game Swarm baseline is 102" as a
   reference roster → demoted per §5.
5. The slice-2 design doc's planned edits to
   `_ROUTED_SPAWN_ALLOWED_TOOLS` and per-harness bridge allowlists →
   superseded by §3.5: slice 03 must NOT touch those constants.

Everything else in the 2026-08-03 design remains the standing target
architecture.
