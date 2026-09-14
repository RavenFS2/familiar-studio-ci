# Flexible Codex-first coordinator design

**Status:** Proposed for the written-spec gate
**Date:** 2026-08-24
**Owner:** FS-OMNI-09
**Base:** `platform/main` at `77435043e49cf55fbb08efa5406c8af3d09341a3`

## Problem

Polly currently declares `claude-sdk` as its default brain and opts into
`smart_routing_harness: auto`. Auto routing can select Codex, Claude, or another
supported harness for the first message, but the selected harness is then
persisted on the session. Provider quota and rate-limit state are not part of
candidate selection, and an existing child session cannot change its harness
through `sys_session_send`.

This creates two practical failures:

1. a Claude limit can repeatedly select or retain an unusable Claude route;
2. retrying a failed coordinator turn on another provider can duplicate tools,
   filesystem writes, or external effects when the first turn's effect is not
   proven absent.

The system needs a Codex-first coordinator and provider-aware routing, not a
prompt instruction that asks an LLM to guess whether a provider is available.
Provider readiness, cooldowns, replay authority, and route binding remain
deterministic platform decisions.

## Current-state evidence

At the exact base above:

- `examples/polly/config.yaml` declares `harness: claude-sdk` and
  `smart_routing_harness: auto`;
- `route_session_harness` can choose a harness and model for an auto session;
- the first-message orchestration path persists the concrete
  `harness_override`, so later messages do not rerun cross-family selection;
- `sys_session_send` treats the child harness and model as create-time state;
- `POST /sessions/{id}/switch-agent` supports an idle-only, user-visible agent
  switch, but it changes the bound agent bundle and is not a turn replay
  primitive;
- `omnigent/runtime/failure_classification.py` records generic failures but is
  not a provider-quota admission gate;
- some adapters already emit `rate_limit_exceeded`, while a real Claude
  subscription limit can still arrive as a generic `runner_error` message.

The focused baseline collected on Windows completed 316 tests and reported 14
pre-existing environment/platform failures: eight Smart Routing tests require
the optional `databricks` SDK, and six subagent-router tests call POSIX-only
`os.fchmod`. The Polly E2E bootstrap additionally searches only for
`.venv/bin/python`; a Windows uv environment provides `.venv/Scripts/python.exe`.
These baseline failures are outside FS-OMNI-09 and are not hidden by this design.

## Goals

1. Make Codex the preferred coordinator brain when the user has not explicitly
   pinned another provider.
2. Detect quota exhaustion and transient rate limits at provider adapters and
   expose a typed, redacted failure signal.
3. Prevent known-unavailable provider routes from being selected until their
   cooldown expires or an operator clears it.
4. Keep a route stable for a coordination wave so temporary recovery does not
   cause provider flapping.
5. Permit at most one automatic fallback for policy-equivalent cheap work only
   when the failed attempt is terminal and proven pre-effect.
6. Produce a visible, immutable receipt for every provider decision and
   fallback.
7. Preserve explicit user provider/model overrides, provider capability rules,
   and existing non-coordinator Smart Routing behavior.

## Non-goals

- No hidden provider swap inside a live native harness turn.
- No replay when assistant output, a tool call, a mutation, or an external
  effect may have occurred.
- No global multi-project quota scheduler, billing optimizer, or fairness
  allocator in this milestone.
- No UI quota dashboard or general policy editor in this milestone.
- No install, merge, push, release, or `LIVE-RUN` from the FS-OMNI-09 lane.
- No edits to paths owned by FS-OMNI-05, FS-OMNI-06, ACP, or FS-OMNI-08.
- No provider availability decision delegated to an LLM.

## Design principles

### Deterministic authority

The model may propose a worker or model, but platform code filters provider
readiness and cooldowns, selects among allowed candidates, binds the route, and
decides whether replay is legal. A prompt cannot clear a cooldown or assert that
an effect did not happen.

### Codex-first, not Codex-only

The default coordinator policy ranks the catalog-resolved Codex harness before
Claude. Claude remains available for explicitly pinned sessions and for roles
whose policy requests a scarce high-value route, such as architecture review or
independent final review. If Codex is unavailable or cooling down, the policy
may select Claude; if Claude is unavailable, it may select the next configured
and catalog-confirmed route.

No model name is hardcoded. Candidate models come from the current harness
catalog and user-visible configuration.

### Sticky waves

A successful route selection produces a binding for one `wave_id`. All turns
and child dispatches governed by that binding keep the same provider until the
wave reaches a checkpoint, the binding becomes terminally unavailable, or the
user explicitly replans. A provider becoming healthy during the wave does not
pull work back automatically.

### Fail closed under ambiguity

Automatic fallback is an optimization for attempts that provably did nothing.
It is not a recovery strategy for uncertain effects. An ambiguous attempt enters
`reconciliation_required`; the system emits a receipt and waits for a new plan
or user action.

## Core contracts

### Provider route key

`ProviderRouteKey` identifies the quota domain without containing a secret:

```text
provider_family   canonical family such as codex or claude
harness            catalog harness such as codex or claude-sdk
credential_scope   optional opaque, non-secret local account/profile id
model_scope        optional model id only when the provider reports model quota
```

The minimum key is `(provider_family, harness)`. Raw tokens, API keys, command
arguments, and provider error bodies are never persisted in this key.

### Typed provider limit signal

Provider adapters normalize only recognized limit failures:

```text
ProviderLimitSignal
  limit_event_id: stable adapter event id
  attempt_id: stable provider attempt id
  input_item_id: stable saved input id
  kind: quota_exhausted | rate_limited
  route_key: ProviderRouteKey
  provider_code: bounded stable code
  retry_at: optional UTC timestamp
```

The signal is safe for routing and receipts. Raw stderr and exception messages
remain in existing restricted diagnostics and are not copied into route state.

Classification order is strict:

1. prefer an adapter-native structured code and structured retry time;
2. map a bounded allow-list of known provider codes/statuses;
3. use narrowly tested message signatures only at the provider adapter boundary;
4. otherwise retain the existing generic failure and do not start cooldown or
   automatic fallback.

False positives are more dangerous than missed failover because they can hide a
real execution error. Therefore generic `runner_error` is not a limit unless a
provider-specific classifier recognizes it.

### Effect proof

Provider classification and effect authority are separate contracts. The
provider adapter cannot declare an attempt safe to replay. The executor/control
plane records:

```text
AttemptEffectEvidence
  attempt_id
  terminal: bool
  provider_process_stopped: bool
  assistant_output_observed: bool | unknown
  tool_call_observed: bool | unknown
  mutation_observed: bool | unknown
  external_effect_observed: bool | unknown
```

The control plane joins `ProviderLimitSignal` and `AttemptEffectEvidence` by
`attempt_id` and derives `pre_effect | committed | unknown`. Neither provider
text nor an adapter-supplied assertion can override executor evidence.

`effect=pre_effect` is legal only when all of these facts are proven by the
executor boundary:

- the provider attempt reached a terminal failure;
- no assistant output item was accepted;
- no tool call was emitted or acknowledged;
- no workspace mutation receipt was produced;
- no external-effect receipt was produced;
- the harness process is stopped or the request is otherwise known unable to
  continue asynchronously.

Missing telemetry yields `unknown`, never `pre_effect`.

### Attempt ledger and dispatch outbox

Replay protection is durable and does not depend on receiving a limit event only
once. `CoordinatorAttemptLedger` has a unique `attempt_id` and stores its
`input_item_id`, wave, generation, terminal effect proof, and an optional
`fallback_claim_id`. The limit-event table has a unique `limit_event_id`.

Claiming a fallback is one storage transaction that:

1. inserts or recognizes the limit event idempotently;
2. atomically transitions the attempt from `terminal_pre_effect` to
   `fallback_claimed` with compare-and-set;
3. upserts the monotonic cooldown;
4. persists the new binding, route receipt, and one dispatch-outbox record.

The outbox record uses `fallback_claim_id` as the replay idempotency key. A
dispatcher may deliver it more than once after a crash, but the generation
admission boundary accepts that key once and returns the original admission on
duplicates. Therefore the guarantee is one fallback generation and one admitted
input item, not an impossible claim that a distributed transport delivers only
once.

If the transaction or compare-and-set does not commit, no fallback dispatch is
authorized. If a process stops after commit, the normal outbox recovery resumes
the already-authorized dispatch without creating another generation.

### Durable cooldown state

`ProviderCooldownStore` is an interface with an injected clock. Production uses
the existing local durable store boundary; unit tests use an in-memory fake.
Each record contains:

```text
route_key
kind
first_observed_at
last_observed_at
cooldown_until
consecutive_limit_count
source_provider_code
```

Updates are atomic and monotonic: a shorter or older report cannot move
`cooldown_until` backwards. The record survives a server restart and is shared
by sessions on the same local platform instance.

When the provider supplies a valid future retry time, the store honors that
timestamp exactly; it must not retry a weekly or monthly quota early. A past
retry time is normalized to one second from the injected current time, and a
malformed time falls back to the defaults below. When no valid time is supplied:

- `rate_limited` starts at 120 seconds;
- `quota_exhausted` starts at 3600 seconds;
- repeated recognized limits double the default duration up to 24 hours.

A terminal successful provider turn resets the consecutive count after the
current wave checkpoint. Expiry makes the route eligible for one new attempt;
another limit reopens the cooldown. An explicit operator reset is audited.

### Pure route policy

`CoordinatorRoutePolicy.select` is a pure function over:

```text
role and requested capabilities
explicit user provider/model override
ordered configured routes
catalog readiness snapshot
cooldown snapshot
current wave binding
attempt history and fallback budget
```

It returns a decision, not an executor:

```text
selected(candidate, reason)
keep_binding(binding, reason)
replan_required(reason)
unavailable(reason)
```

Selection precedence is:

1. preserve a valid sticky binding;
2. honor an explicit user override, failing visibly if unavailable;
3. filter candidates absent from the live catalog;
4. filter candidates whose cooldown is active;
5. filter candidates lacking required capabilities or independent-review
   separation;
6. choose the first configured candidate, with Codex first for `coordinator`;
7. if none remain, return `unavailable` with the nearest known retry time.

An explicit provider pin is never silently overridden. The system reports the
limit and offers a replan instead.

### Route binding

```text
CoordinatorRouteBinding
  binding_id
  wave_id
  generation
  provider_family
  harness
  model
  credential_scope
  selected_at
  sticky_until: wave_checkpoint
```

Bindings are immutable. A fallback creates the next generation with a new
binding and links it to the previous receipt; it never mutates the active
harness identity in place.

### Route receipt

Every selection, rejection, cooldown, fallback, and reconciliation transition
emits a redacted receipt. `previous_receipt_id` forms the ordered per-wave
transition chain, while `binding_id` links every action to the immutable route
binding it concerns; actions before any binding use `binding_id=null`:

```text
CoordinatorRouteReceipt
  receipt_id
  previous_receipt_id
  session_id
  wave_id
  generation
  binding_id
  blueprint_revision_id
  action: selected | kept | rejected | unavailable | cooled_down |
          cooldown_reset | fallback_claimed | fallback_dispatched |
          replan_required | replan_accepted
  requested_capability
  from_provider / from_harness / from_model
  to_provider / to_harness / to_model
  account_slot
  cli_version / adapter_version
  effort / context_window / turn_limits
  effective_tool_policy_fingerprint
  delegation_policy_fingerprint
  write_policy_fingerprint
  reason_code
  trigger_code
  attempt_id
  fallback_claim_id
  retry_at
  effect
  replayed_input_item_id
  created_at
```

The receipt is available to the UI/event stream and structured logs. It omits
raw provider messages, prompts, secrets, and environment values.

## Coordinator flow

### New coordinator or new wave

1. Resolve the ordered route policy and the live harness/model catalog.
2. Read the cooldown snapshot.
3. Select a route with `CoordinatorRoutePolicy`.
4. Persist the immutable binding and `selected` receipt before dispatch.
5. Start a fresh provider session for that generation.
6. Keep the route through the wave checkpoint.

The default Polly-compatible coordinator profile uses Codex first. Existing
Polly behavior remains available as a compatibility profile during rollout;
explicit CLI `--harness` and `model_override` keep their current authority.

### Recognized provider limit before effects

1. The provider adapter emits a typed `ProviderLimitSignal` without an effect
   claim.
2. The executor boundary records `AttemptEffectEvidence`; the control plane
   derives `pre_effect` only when every required fact is affirmative.
3. Mark the failed attempt terminal with that derived effect proof.
4. For policy-equivalent cheap work, re-run the pure policy excluding active
   cooldowns and the failed route.
5. Atomically claim the fallback, cooldown, fresh generation binding, receipt,
   and dispatch-outbox record.
6. Admit the saved input item under `fallback_claim_id`; duplicate outbox
   delivery returns the original admission.

For coordinator, leadership, architecture, primary coding, and final-audit
roles, step 4 does not authorize dispatch. It produces a visible blueprint delta
and enters the leadership replan flow below.

If any persistence step fails, no replay occurs. The input remains visible as
failed and requires replan.

### Recognized provider limit with ambiguous effects

1. Persist the cooldown if the limit classification itself is reliable.
2. Mark the generation `reconciliation_required`.
3. Emit `replan_required` with the effect state and retry time.
4. Do not select a replacement for replay and do not resend the input.

The user or a later recovery workflow may start a fresh plan after inspecting
the transcript and receipts.

### Leadership handoff

The coordinator is a leadership role, so a provider substitution requires a
visible blueprint replan even when the failed attempt is proven pre-effect. The
platform creates a route-only blueprint delta, recompiles policy and capability
constraints, acquires the required quota lease, records the proposed replacement
and cooldown, and emits `replan_required`. It does not create or dispatch the
replacement generation until the existing plan-gate policy accepts that
blueprint revision and its lease remains valid.

After acceptance, the same transactional fallback claim creates a fresh
generation and visible handoff. The new generation receives only the persisted
transcript, bounded structured handoff state, the saved input item, accepted
blueprint revision, and route receipts. Provider-native hidden state is not
assumed portable. This is never a silent downgrade, and rejecting the replan
leaves the original input failed without replay.

## Configuration

The coordinator profile adds a declarative policy block equivalent to:

```yaml
coordination_routing:
  role: coordinator
  routes:
    - harness: codex
    - harness: claude-sdk
  sticky_until: wave_checkpoint
  automatic_fallback:
    roles: [research.fast, transform.bulk]
    recognized_limits_only: true
    require_pre_effect: true
    max_replays_per_input: 1
  leadership_requires_blueprint_replan: true
```

Configuration expresses order and capability intent. It cannot add leadership,
primary coding, architecture, or final-audit roles to automatic fallback; weaken
the pre-effect gate; increase replay above one; expose unavailable catalog
entries; or override platform authority.

## Integration boundaries

The implementation is divided so the pure policy and typed contracts can land
without touching an active owner.

### Phase A: provider-limit kernel

- add typed provider-limit and cooldown contracts in a new runtime module;
- add durable store adapter and injected-clock tests;
- add the pure `CoordinatorRoutePolicy`, bindings, and receipts;
- no session orchestration changes.

### Phase B: adapter normalization

- translate recognized Claude and Codex limit failures at their adapter
  boundaries;
- preserve all unrelated error codes and diagnostics;
- prove structured-code precedence, redaction, retry-time parsing, and unknown
  failure controls.

### Phase C: Codex-first admission for new sessions and workers

- filter Smart Routing candidates through readiness and cooldown snapshots;
- select Codex first for the coordinator role;
- apply sticky wave bindings to new child/coordinator generations;
- expose decision receipts;
- keep explicit provider/model pins fail-loud.

### Phase D: terminal failover integration

- wire the durable attempt ledger, compare-and-set fallback claim, and dispatch
  outbox after terminal pre-effect limit failures;
- limit automatic fallback to policy-equivalent cheap work;
- require an accepted visible blueprint replan for coordinator and other
  leadership substitutions;
- create a fresh generation and structured handoff;
- route ambiguous attempts to reconciliation;
- reuse or extract the idle session-transition service rather than duplicating
  `switch-agent` invariants.

Phase D may start only after FS-OMNI-06 releases or explicitly transfers its
ownership of:

- `omnigent/server/routes/_sessions/helpers.py`;
- `omnigent/runner/app.py`;
- their owned tests.

Until then, FS-OMNI-09 stops before editing those paths. The implementation
plan must claim every other production and test path in `LANES.md` before the
first product edit.

### Phase E: compatibility profile and operator controls

- ship the Codex-first coordinator profile without silently rewriting existing
  user profiles;
- surface current binding, cooldown reason, and retry time;
- support audited cooldown reset and explicit replan;
- retain the legacy Polly profile for rollback during the compatibility window.

## Acceptance criteria

### Policy and cooldown

- A healthy Codex route wins the default coordinator selection over a healthy
  Claude route.
- A cooling Codex route is skipped and healthy Claude is selected.
- A cooling Claude route is not selected repeatedly by later sessions.
- A valid provider-supplied future retry time is honored exactly; past and
  malformed values follow the documented safe normalization.
- Repeated recognized limits increase, never shorten, cooldown.
- Cooldown survives store reopen/server restart.
- The same wave retains its bound provider after another provider recovers.
- Explicit provider pins fail visibly and never auto-switch.

### Failure classification

- Structured quota and rate-limit codes produce the typed signal.
- Known Claude subscription-limit and Codex rate-limit fixtures map correctly.
- Unrecognized `runner_error`, authentication, network, cancellation, and
  internal errors remain non-limit failures.
- Receipts and durable records contain no raw error text or secret material.

### Replay safety

- A terminal pre-effect limit in policy-equivalent cheap work can create one
  fallback generation and admit the same input once.
- A coordinator or leadership limit produces a visible blueprint replan and
  cannot dispatch a replacement generation before that revision is accepted.
- Any assistant output, tool call, mutation, external effect, live process, or
  missing effect telemetry prevents replay.
- Failure to persist cooldown, binding, receipt, or generation prevents replay.
- The original provider cannot execute after the terminal handoff.
- Duplicate limit events and duplicate outbox deliveries cannot create a second
  generation or input admission.

### Compatibility and observability

- Existing explicit `--harness` and model overrides preserve behavior.
- Non-coordinator Smart Routing selections are unchanged unless they explicitly
  opt into the provider-limit policy.
- Legacy Polly remains launchable during rollout.
- Every route generation has one queryable binding and a complete receipt
  chain.
- User-visible events explain provider, harness, model, reason, and retry time
  without leaking raw provider output.

## Verification strategy

Implementation follows red-green-refactor and mutation calibration:

1. pure policy matrices with an injected clock;
2. durable store reopen, monotonic upsert, and concurrent-update tests;
3. adapter fixture tests for each recognized and control failure;
4. routing integration tests for Codex-first, cooldown filtering, explicit pin,
   and sticky binding;
5. failover tests proving one cheap-work admission only under pre-effect
   evidence and a mandatory accepted blueprint revision for leadership;
6. mutations that remove cooldown filtering, sticky binding, the effect gate,
   or idempotency protection must each make the matching test fail;
7. focused suites, lint/typecheck, relevant build/package checks, and then a
   bounded full suite with all pre-existing failures reported separately.

Windows-incompatible baseline tests remain visible. They are neither marked
passing nor repaired inside this lane unless ownership and scope are explicitly
expanded.

## Rollout and rollback

1. Land the kernel and adapter mapping behind an inactive policy path.
2. Enable the Codex-first policy only in the new coordinator compatibility
   profile.
3. Verify fresh-session selection and receipts in an isolated test deployment.
4. Enable cheap-work pre-effect failover and leadership replan only after their
   exact integration review.
5. Promote the profile to default only under Integration/LIVE-RUN ownership.

Rollback disables the profile/policy path and leaves existing sessions on their
immutable bindings. Durable cooldown records may remain; inactive policy code
does not consult them. No rollback mutates provider transcripts or replays an
input.

## Deferred work

- a cross-project global quota governor and fair scheduler;
- distributed cooldown coordination across multiple servers;
- automatic budget allocation between providers;
- rich UI policy editing and quota dashboards;
- automatic migration of already-running coordinator sessions;
- general-purpose mid-session harness switching;
- more than one automatic fallback per input item.

These require separate specs and lanes. They are not implied by this design.
