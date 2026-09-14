# Scheduled Task Terminal Decision Barrier

**Status:** Approved in conversation on 2026-09-01; implementation planning
waits for review of this written specification.

## Goal

Stop Familiar Studio from reporting a scheduled automation as successful merely
because its agent transport became `idle`. A run may reach the compatibility
status `succeeded` only after deterministic application code accepts the
completion evidence required by that run's immutable contract.

The first governed contract consumes the existing append-only
`DeliveryReceipt`. It preserves legacy scheduled-task behavior by making the
new barrier explicit and opt-in for existing generic automations.

## Why this is the next Frankenstein slice

The design borrows invariants, not runtimes:

- **Omnigent:** keep its scheduled-task store, event-driven completion hook,
  lazy stale-run reconciler, and append-only `DeliveryReceipt` store.
- **SuperQode:** preserve a versioned, inspectable execution contract and an
  explicit delivery decision backed by bounded evidence.
- **Restate and Temporal:** borrow deterministic replay and idempotency
  discipline: retries must resolve to an already-recorded decision or stop in
  an ambiguous state instead of repeating an uncertain effect.
- **Dagger:** borrow content-addressed identity: bind a decision to canonical
  inputs and evidence rather than to mutable names or latest-state lookup.

Familiar Studio does **not** embed Restate, Temporal, Dagger, or a second job
runner. The useful semantics are implemented in the control plane already
owned by FS.

Primary donor references:

- <https://github.com/SuperagenticAI/superqode>
- <https://docs.restate.dev/guides/request-lifecycle>
- <https://docs.temporal.io/>
- <https://docs.dagger.io/api/reference/directory/>

## Current gap

The current flow is:

1. `scheduled/fire.py` creates a `ScheduledTaskRun` with `status="running"`.
2. `_publish_status` observes the fired conversation becoming `idle` or
   `failed`.
3. `session_live_state.persist_scheduled_run_completion` maps `idle` directly
   to `status="succeeded"` and `failed` directly to `status="failed"`.
4. `ScheduledTaskStore.update_run` conditionally writes the terminal row only
   while its status is `running`.

This is transport completion, not task completion. It can produce a false
green when the agent stopped normally but its implementer/reviewer gate emitted
`NOT_READY`, emitted no receipt, or emitted contradictory receipts.

The existing `DeliveryReceipt` already records a stronger task-level signal,
but it is not connected to scheduled-run finalization. It also remains bounded:
`READY_FOR_HUMAN_MERGE` describes submitted evidence and is not proof that FS
observed the candidate tree, performed a merge, or executed the resulting
artifact.

## Compatibility boundary

Every `ScheduledTask` receives a validated `completion_contract`:

| Value | Meaning |
| --- | --- |
| `transport.v1` | Preserve the legacy rule for completed generic automations. |
| `delivery_receipt.v1` | Require one unambiguous `DeliveryReceipt` under the fired parent conversation. |

The database and API default is `transport.v1`. Existing tasks therefore keep
their behavior. New FS governance templates must opt in explicitly to
`delivery_receipt.v1`; changing the global default is a later product decision
with migration and UX evidence.

An update to a task changes only future firings. A running or terminal run never
re-reads the mutable task row.

Unknown contract values are rejected at create/update boundaries. They never
silently fall back to `transport.v1`.

## Immutable run contract

At fire time, the run snapshots:

- `completion_contract`;
- `task_contract_version`.

`task_contract_version` is the lowercase SHA-256 of canonical UTF-8 JSON with
sorted keys, compact separators, and this domain marker:

`familiar-studio.scheduled-task-contract.v1`

The canonical payload contains all execution-affecting task inputs available at
fire time:

- task id, workspace id, and user id;
- prompt, agent id, workspace, host id, and execution target;
- model override, reasoning effort, permission mode, and maximum cost;
- recurrence rule, timezone, base branch, and completion contract.

It excludes display name and mutable bookkeeping such as `state`, `created_at`,
`updated_at`, `last_run_at`, and `last_run_conversation_id`. The run id and
scheduled occurrence are bound later by the terminal-decision fingerprint.

The canonicalizer is a pure function. Equivalent mappings produce the same
digest regardless of insertion order. Any execution-affecting change produces
a different digest.

## Terminal decision model

Add a pure control-plane evaluator in
`omnigent/orchestration/terminal_decision.py`. It performs no I/O and receives:

- scheduled run id;
- snapshotted `completion_contract` and `task_contract_version`;
- transport outcome: `completed`, `failed`, or `unknown`;
- zero or more immutable receipts returned for the run's conversation.

It returns a frozen `TerminalDecision` with:

- `decision`: `accepted`, `rejected`, or `ambiguous`;
- ordered `reason_codes`;
- optional `delivery_receipt_id` and `delivery_request_fingerprint`;
- `decision_fingerprint`.

Only this evaluator decides semantic completion. Prompts and model output may
request or supply evidence; they cannot assign the decision.

### Decision table

| Contract | Transport | Receipts | Decision | Required reason |
| --- | --- | ---: | --- | --- |
| `transport.v1` | `completed` | ignored | `accepted` | none |
| `transport.v1` | `failed` | ignored | `ambiguous` | `TRANSPORT_FAILED` |
| any | `unknown` | ignored | `ambiguous` | `TRANSPORT_OUTCOME_UNKNOWN` |
| `delivery_receipt.v1` | `failed` | ignored | `ambiguous` | `TRANSPORT_FAILED` |
| `delivery_receipt.v1` | `completed` | zero | `ambiguous` | `MISSING_DELIVERY_RECEIPT` |
| `delivery_receipt.v1` | `completed` | more than one distinct row | `ambiguous` | `MULTIPLE_DELIVERY_RECEIPTS` |
| `delivery_receipt.v1` | `completed` | one well-formed `READY_FOR_HUMAN_MERGE` | `accepted` | none |
| `delivery_receipt.v1` | `completed` | one `NOT_READY` | `rejected` | `DELIVERY_NOT_READY`, then receipt reason codes |
| `delivery_receipt.v1` | `completed` | one malformed/unknown outcome | `ambiguous` | `MALFORMED_DELIVERY_RECEIPT` |
| unsupported contract | any | any | `ambiguous` | `COMPLETION_CONTRACT_UNSUPPORTED` |

A READY receipt is well formed only when its `reason_codes` tuple is empty.
Exact request replay does not create a second row because
`DeliveryReceiptStore.add` is unique by `request_fingerprint`. Two distinct
receipt rows are not interpreted as “latest wins”; the first slice fails closed
as ambiguous. A future repair-loop design may add an explicit final-receipt
binding, but must not infer it from timestamps.

`accepted` for `delivery_receipt.v1` means only that the existing delivery-gate
contract was accepted. It does not upgrade requester-reported evidence into
server-observed artifact, merge, runtime-reachability, or LIVE-RUN proof.

### Decision fingerprint

`decision_fingerprint` is SHA-256 over canonical JSON with domain marker
`familiar-studio.terminal-decision.v1` and:

- scheduled run id and scheduled timestamp;
- completion contract and task contract version;
- transport outcome;
- decision and ordered reason codes;
- delivery request fingerprint, or `null`.

The receipt id is stored as a lookup reference but is not the idempotency
identity; `request_fingerprint` is the stable replay identity.

## Persistence design

Extend the existing two scheduled-task tables through one migration. Do not add
a second event store or terminal-decision table.

### `scheduled_tasks`

- `completion_contract TEXT NOT NULL DEFAULT 'transport.v1'`

### `scheduled_task_runs`

- `completion_contract TEXT` — immutable fire-time snapshot;
- `task_contract_version TEXT` — immutable digest or migration sentinel;
- `transport_outcome TEXT` — `completed`, `failed`, or `unknown`;
- `transport_error TEXT` and `transport_error_code TEXT` — raw transport
  failure detail, separate from semantic compatibility projection;
- `task_decision TEXT` — `accepted`, `rejected`, or `ambiguous`;
- `decision_reason_codes TEXT` — JSON array in evaluator order;
- `delivery_receipt_id TEXT` and `delivery_request_fingerprint TEXT`;
- `decision_fingerprint TEXT`.

Run fields are exposed by `ScheduledTaskRun`; JSON conversion remains owned by
the scheduled-task store. The run row already has the workspace partition at
the database layer, so this slice does not introduce another tenancy key.

### Atomic finalization

Replace semantic uses of `update_run` with one store operation:

`finalize_run(run_id, decision, finished_at, transport_error, transport_error_code)`

The method writes the transport fields, semantic fields, receipt binding,
fingerprint, compatibility status, and compatibility error in one transaction
guarded by `WHERE status = 'running'`. It returns the updated run or `None` when
another event/reconciler already finalized it.

Compatibility projection is deterministic:

| Contract / decision | Existing `status` | Existing `error_code` |
| --- | --- | --- |
| any / `accepted` | `succeeded` | `null` |
| any / `rejected` | `failed` | `task_rejected` |
| `delivery_receipt.v1` / `ambiguous` | `failed` | `task_decision_ambiguous` |
| `transport.v1` / failed or stale `ambiguous` | `failed` | preserve the prior transport code, including `incomplete` |

Raw transport error fields always preserve the prior failure classification.
For governed decisions, the existing `error` field contains a bounded
human-readable semantic summary and the structured reason-code array is
authoritative. For `transport.v1`, existing failure/error behavior remains
byte-for-byte compatible at the API boundary while the new semantic field makes
its uncertainty visible to new clients.

Fire-time failures and skips that occur before a run reaches `running` retain
their current store path and do not fabricate a terminal decision.

## Runtime flow

1. The fire path computes the contract digest and creates the run with its two
   immutable snapshots before dispatch.
2. `_publish_status` remains unchanged. Its current `"succeeded"` hint is
   reinterpreted inside `persist_scheduled_run_completion` as transport
   `completed`; its `"failed"` hint becomes transport `failed`.
3. `session_live_state.configure` also receives the existing
   `DeliveryReceiptStore`.
4. On the same ordered background worker, the completion hook resolves the
   still-running run by conversation id. For `delivery_receipt.v1`, it calls
   `list_for_parent(conversation_id)` once.
5. The pure evaluator computes the immutable decision.
6. `finalize_run` commits the decision atomically. A duplicated terminal frame
   sees no running row and becomes a no-op.

The receipt tool persists a receipt before returning its tool result. Therefore
an agent cannot finish after successfully observing that result while the row
is still uncommitted. If receipt lookup itself raises, the best-effort worker
logs and leaves the run `running`; it must not reinterpret unavailable storage
as an empty receipt set.

This design deliberately avoids editing
`omnigent/server/routes/_sessions/helpers.py`; the barrier is installed below
that transport seam.

## Crash and restart contract

The current lazy-on-read stale reconciler remains the sole orphan backstop. No
startup sweep, periodic poll, or second scheduler is added.

`force_fail_stale_runs` changes from a generic `update_run(...failed...)` to a
terminal decision with:

- `transport_outcome="unknown"`;
- `task_decision="ambiguous"`;
- `reason_codes=["TRANSPORT_OUTCOME_UNKNOWN", "STALE_RUN"]`.

It retains the existing conservative six-hour threshold and conditional
running-row update.

Recovery cases are therefore explicit:

- **Duplicate terminal event:** first atomic commit wins; later events no-op.
- **Crash after receipt persistence but before finalization:** the occurrence
  is not redispatched; if no terminal event returns, lazy reconciliation ends
  it as ambiguous.
- **Crash during finalization before commit:** no partial semantic projection is
  visible; lazy reconciliation eventually ends the still-running row as
  ambiguous.
- **Crash after commit:** status and decision are already in the same row;
  replay reads the same fingerprint and cannot overwrite it.
- **Missing external acknowledgement:** never automatically replay the
  occurrence. Surface `ambiguous` for user reconciliation.

Conversation `live_status` is best-effort display state and is not used to
reconstruct acceptance after restart. Treating a persisted/default `idle` as
proof would reintroduce the false-green bug.

The scheduler already stamps `last_run_at` when the occurrence fires. This
slice preserves that occurrence-level deduplication and adds no automatic retry
policy.

## API and tool contract

- Scheduled-task create/update accepts `completion_contract` and rejects
  unsupported values with the existing validation error shape.
- Scheduled-task list/detail returns `completion_contract`.
- Run history returns the transport outcome, semantic decision, ordered reason
  codes, task-contract version, decision fingerprint, and receipt references.
- `sys_scheduled_task_create`, `sys_scheduled_task_update`, and their dispatch
  allowlists expose the same field.
- Generated OpenAPI is updated generator-last from the accepted schema.
- Web UI controls are outside the first vertical; API/tool access is sufficient
  to dogfood an explicitly governed automation.

No existing live task is updated by this slice.

## Migration contract

The migration is based on the current merged migration head.

- Existing tasks and runs receive `completion_contract="transport.v1"`.
- New runs receive a real SHA-256 `task_contract_version` at fire time.
- Historical terminal runs keep all semantic decision columns `NULL`; they are
  visibly decision-unproven and are not falsely backfilled as accepted.
- Historical still-running runs receive the explicit sentinel
  `legacy-unversioned.v1`, so their legacy transport completion can remain
  deterministic without pretending an old task snapshot was reconstructed.
- Downgrade removes only the added columns and restores the old store shape.

Application validation, not an unconstrained database default, governs future
contract values. Migration tests cover upgrade, downgrade, historical terminal
rows, and historical running rows.

## Observability

Structured logs for one terminal decision include only:

- workspace id, scheduled-task id, run id, and conversation id;
- completion contract and task-contract version;
- transport outcome, decision, reason codes, and decision fingerprint;
- receipt id/fingerprint when present;
- whether the conditional finalization won or observed an already-terminal row.

Prompts, receipt evidence payloads, credentials, and raw transcripts are not
copied into these logs.

The product can measure task-level completion as:

- accepted governed runs / all terminal governed runs;
- rejected runs by delivery reason code;
- ambiguous runs by barrier reason code;
- missing-receipt rate separately from NOT_READY rate.

Legacy `transport.v1` runs must not be mixed into a governed-completion KPI.

## Verification strategy

### Pure evaluator

- `transport.v1`: completed accepts; failed and unknown are ambiguous.
- `delivery_receipt.v1`: exactly one valid READY accepts.
- NOT_READY rejects and preserves receipt reason ordering.
- missing, multiple, malformed, failed-transport, unknown-transport, and
  unsupported-contract cases are ambiguous.
- fingerprint output is canonical and changes when any bound field changes.

### Contract snapshot

- mapping order does not change `task_contract_version`;
- every execution-affecting field changes it;
- display/bookkeeping fields do not;
- editing a task after fire cannot change a run snapshot.

### Store and migration

- finalization writes all semantic and transport fields atomically;
- only a running row transitions;
- duplicate and racing finalizers cannot overwrite the first decision;
- JSON reason-code order round-trips;
- migration upgrade/downgrade and historical-row rules hold.

### Event integration

- `idle` plus one READY receipt becomes `succeeded/accepted`;
- `idle` plus NOT_READY becomes `failed/rejected`;
- `idle` plus no receipt never becomes succeeded;
- `idle` plus multiple receipts is ambiguous;
- `failed` remains failed/ambiguous even when a READY receipt exists;
- ordinary interactive sessions remain a cheap no-op;
- duplicate status frames finalize once.

### Recovery

- a dropped completion write stays running before the stale threshold and
  becomes failed/ambiguous after it;
- a committed decision survives duplicate replay unchanged;
- stale reconciliation never redispatches the occurrence;
- best-effort conversation `idle` alone cannot recover acceptance.

### Compatibility and API

- legacy/default task behavior remains `transport.v1`;
- explicit governed tasks round-trip through REST and agent tools;
- unknown contracts are rejected;
- OpenAPI matches the accepted schemas.

Run only focused tests locally. The full suite goes to the public mirror after
an implementation candidate exists and only under its separate integration
authority. Independent read-only exact-artifact review is required before any
integration decision.

## Implementation slices after written-spec approval

1. Pure contracts: canonical task digest, evaluator, entity fields, and unit
   tests.
2. Atomic persistence and migration with store tests.
3. Fire/completion/reconciler wiring with integration tests.
4. REST, agent tools, and generated OpenAPI.
5. Independent review, focused verification, then a separately authorized
   integration decision.

Each slice receives exact path ownership before its first edit. The current
design lane owns only this specification.

## Non-goals

- Installing or embedding another workflow runtime, scheduler, event store, or
  database.
- Treating `READY_FOR_HUMAN_MERGE` as proof of merge, execution, or LIVE-RUN.
- Reconstructing acceptance from model prose or best-effort `live_status`.
- Automatically choosing the latest of multiple receipts.
- Automatically retrying an ambiguous occurrence.
- Changing generic automation defaults or migrating live task configuration.
- Editing the current `_publish_status` helper seam.
- Web UI, install, release, push, merge, or LIVE-RUN work in this lane.

## Acceptance criteria

The vertical is ready for implementation review only when:

1. every new run is bound to an immutable completion contract;
2. semantic decision is made by pure deterministic code;
3. all terminal metadata and compatibility status commit atomically once;
4. missing or contradictory governed evidence cannot produce `succeeded`;
5. crashes and duplicate events do not repeat an occurrence or overwrite its
   first durable decision;
6. legacy tasks remain compatible through explicit `transport.v1`;
7. UI/API truth distinguishes transport outcome, task decision, and evidence
   boundary;
8. no second runtime, store, scheduler, or hidden authority path is introduced.
