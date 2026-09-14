# Terminal Decision Barrier Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bind every scheduled-task firing to an immutable completion contract and make one deterministic, durable terminal decision that cannot turn missing or contradictory governed evidence into a successful run.

**Architecture:** Extend the existing scheduled-task entities, tables, fire path, event-driven completion hook, and lazy stale reconciler. A new pure evaluator computes the semantic decision and canonical fingerprints; the existing scheduled-task store commits the evaluator output and legacy status projection with one conditional transaction. Existing automations default to transport.v1, while explicitly governed automations opt in to delivery_receipt.v1 and consume the existing DeliveryReceiptStore.

**Tech Stack:** Python 3.12, frozen dataclasses, hashlib/json canonicalization, SQLAlchemy 2.x, Alembic, FastAPI/Pydantic, pytest, Ruff, Pyrefly.

**Spec:** [Scheduled Task Terminal Decision Barrier](../specs/2026-09-01-terminal-decision-barrier-design.md)

## Global Constraints

- Work only in **C:\FamiliarStudio-terminal-decision-01** on branch **codex/fs-terminal-decision-01**.
- The approved design is commit **753e37e5b885d9341bb55390a854ccb23759d38b**, based on **7b5f783fd713dadc1788e2c1aeb699ddc6330168**.
- Before any product edit, refresh **D:\Raven CLI\STAGE.md**, **OMNIGENT-PLAN.md**, **METRIC.md**, and the current row in **LANES.md**; record one exact writer scope there.
- Require two fresh resource probes with available RAM at least 2 GiB and C: free space at least 4 GiB. A failed gate stops the writer without changing task identity or paths.
- Obtain an independent read-only APPROVE on the exact spec commit plus this plan commit before Task 1. User approval is the plan gate; it does not replace independent technical review.
- One mutating scope has one owner. Transfer the exact paths listed by each task before its first edit; the reviewer remains read-only.
- Do not edit **omnigent/server/routes/_sessions/helpers.py** or change **_publish_status**. The barrier belongs below that transport seam.
- Do not add another scheduler, runtime, event store, terminal-decision table, startup sweep, periodic poll, or automatic occurrence retry.
- Do not modify a live task configuration. The database/API default remains **transport.v1**; only explicit callers select **delivery_receipt.v1**.
- Do not touch the installed/running copy at **/home/user/fs-server**. No install, merge, push, release, restart, or LIVE-RUN is authorized by this plan.
- Run only focused tests locally. A full suite may run on the public mirror only after a candidate exists and separate integration ownership is granted.
- Preserve the evidence boundary: READY_FOR_HUMAN_MERGE is a submitted delivery-gate result, not proof of merge, runtime reachability, installation, or LIVE-RUN.
- **R-001:** a product RED counts only when pytest collects and executes the test body and reports an assertion or explicit missing-behavior/API failure. Collection, import, fixture setup, or dependency failure is infrastructure evidence only; fix or record it before claiming RED or GREEN.
- **R-002:** treat each task's behavior list as the complete acceptance contract, but implement it through the smallest behavior-level **RED -> minimal GREEN -> refactor** cycles. Never write the whole test batch before the first product change; run the new failing behavior, add only enough code to pass it, rerun, then advance to the next behavior.
- Each implementation task ends with focused verification, exact diff review, then the listed commit. Do not bundle unrelated cleanup.

---

## Exact Seam Map

| Responsibility | Existing seam | Planned change |
| --- | --- | --- |
| Task/run data | omnigent/entities/scheduled_task.py | Add immutable contract and terminal-decision fields |
| Pure control plane | omnigent/orchestration | Add terminal_decision.py; no I/O |
| Relational schema | omnigent/db/db_models.py and Alembic head zd2e3f4a5b6c | Extend the two existing scheduled-task tables |
| Store boundary | omnigent/stores/scheduled_task_store | Validate contracts, atomically persist the pre-effect running intent and occurrence stamp, then finalize atomically |
| Fire-time snapshot | omnigent/server/scheduled/fire.py | Compute snapshots after session/owner grant and persist the running intent before dispatch; keep create_run for earlier failures/skips |
| Normal completion | omnigent/server/session_live_state.py | Reinterpret existing status hint as transport outcome, evaluate, finalize |
| Orphan recovery | omnigent/server/scheduled/run_reconciler.py | Finalize stale runs as unknown/ambiguous without redispatch |
| Store wiring | omnigent/server/app.py | Pass the already-existing DeliveryReceiptStore to session_live_state |
| REST contract | omnigent/server/routes/scheduled_tasks.py | Create/update contract field and truthful run history |
| Agent tools | omnigent/tools/builtins/scheduled_tasks.py and omnigent/runner/tool_dispatch.py | Expose the same validated field |
| Generated schema | scripts/dump_openapi.py, tests/server/test_openapi_drift.py, and openapi.json | Mount the conditional scheduled-task router with one existing-store instance, prove route/schema presence, then regenerate last |

## Pre-execution Review Gate

- [ ] **Step 1: Prove identity and scope.** Record branch, HEAD, clean status, fresh LANES row, two RAM probes, and C:/D: free space. Stop if branch, HEAD, ownership, or resource gates differ from this plan.
- [ ] **Step 2: Run an independent read-only contract review.** Give the reviewer the exact spec commit, plan commit, acceptance criteria, allowed paths, forbidden helper path, and no-runtime/no-integration boundary.
- [ ] **Step 3: Resolve only blocking plan findings.** Amend this plan in its own bounded commit, rerun the independent review, and record APPROVE before product-code ownership transfers.

---

## Task 1: Pure Contracts, Fingerprints, and Entity Shape

**Files:**

- Create: **omnigent/orchestration/terminal_decision.py**
- Modify: **omnigent/entities/scheduled_task.py**
- Create: **tests/orchestration/test_terminal_decision.py**

- [ ] **Step 1: Start with one executable entity RED, then drive the pure contract one behavior at a time.**

Create the test file with only the existing entity import and this first test; do not import the not-yet-created terminal_decision module during the first cycle:

~~~python
from omnigent.entities import ScheduledTask


def test_scheduled_task_defaults_to_transport_completion_contract() -> None:
    task = ScheduledTask(
        id="task-1",
        name="nightly",
        prompt="ship",
        rrule="FREQ=DAILY",
        user_id="user-1",
        agent_id="agent-1",
        timezone="UTC",
        created_at=1,
    )
    assert task.completion_contract == "transport.v1"
~~~

After this first cycle is GREEN, complete the following acceptance matrix by adding only the next smallest test or parameter row, executing it with **-x**, adding the minimal implementation, rerunning, and refactoring only while GREEN.

Cover these exact outcomes:

- transport.v1 + completed → accepted with no reasons and no receipt binding;
- transport.v1 + failed → ambiguous / TRANSPORT_FAILED;
- any supported contract + unknown → ambiguous / TRANSPORT_OUTCOME_UNKNOWN;
- delivery_receipt.v1 + one READY_FOR_HUMAN_MERGE receipt with empty reasons → accepted;
- delivery_receipt.v1 + one NOT_READY receipt → rejected with DELIVERY_NOT_READY followed by the receipt reasons in their original order;
- zero receipts → ambiguous / MISSING_DELIVERY_RECEIPT;
- multiple distinct receipts → ambiguous / MULTIPLE_DELIVERY_RECEIPTS;
- malformed READY-with-reasons, missing receipt identity/fingerprint, or unknown receipt outcome → ambiguous / MALFORMED_DELIVERY_RECEIPT;
- failed transport ignores even a READY receipt;
- unsupported completion contract fails closed with COMPLETION_CONTRACT_UNSUPPORTED;
- stale unknown transport appends STALE_RUN after TRANSPORT_OUTCOME_UNKNOWN;
- exactly one selected receipt binds both its id and request fingerprint; missing/multiple/transport-ignored evidence binds neither;
- equal inputs yield the same lowercase 64-hex decision fingerprint;
- changing run id, scheduled_at, completion contract, task-contract version, transport outcome, decision reasons, or selected request fingerprint changes that fingerprint;
- TerminalDecision is frozen and reason codes normalize to a tuple.

Also cover task-contract canonicalization:

- equivalent task mappings built in different insertion orders hash identically;
- each execution-affecting field changes the digest independently;
- name, state, created_at, updated_at, last_run_at, and last_run_conversation_id do not change it;
- the digest is lowercase 64-hex.

- [ ] **Step 2: Execute the first RED test body.**

~~~powershell
uv run --group test pytest tests/orchestration/test_terminal_decision.py::test_scheduled_task_defaults_to_transport_completion_contract -q
~~~

Expected result: pytest collects one test, executes it, and reports one failure because ScheduledTask has no completion_contract API. Any collection/import/setup error is R-001 infrastructure and does not satisfy this step.

- [ ] **Step 3: Add the first minimal entity GREEN, then evolve the remaining entity shape behind executed REDs.**

Add only **completion_contract: str = "transport.v1"** to ScheduledTask, rerun the exact Step 2 node to GREEN, and only then add the next entity-shape assertion. Introduce the ScheduledTaskRun field group below only after its test body has executed and failed on the missing shape; keep persistence logic out of this task.

Add these defaulted fields after the current ScheduledTaskRun fields:

~~~python
completion_contract: str = "transport.v1"
task_contract_version: str | None = None
transport_outcome: str | None = None
transport_error: str | None = None
transport_error_code: str | None = None
task_decision: str | None = None
decision_reason_codes: tuple[str, ...] | None = None
delivery_receipt_id: str | None = None
delivery_request_fingerprint: str | None = None
decision_fingerprint: str | None = None
~~~

Normalize decision_reason_codes to a tuple only when it is not None. This preserves the truthful distinction between a historical/unproven NULL decision and a proven accepted decision with an empty reason array.

- [ ] **Step 4: Implement the pure control-plane module in smallest RED/GREEN cycles.**

For every remaining behavior in Step 1, first add only that next test/parameter row and run this exact command until it reports the intended executed failure:

~~~powershell
uv run --group test pytest tests/orchestration/test_terminal_decision.py -x -q
~~~

Add only the branch, validation, or canonicalization logic needed for that failure, rerun the same command to GREEN, and then advance. Do not populate the whole matrix before implementing its first behavior.

Define these public constants and closed value sets:

~~~python
TRANSPORT_COMPLETION_CONTRACT = "transport.v1"
DELIVERY_RECEIPT_COMPLETION_CONTRACT = "delivery_receipt.v1"
LEGACY_UNVERSIONED_TASK_CONTRACT = "legacy-unversioned.v1"
SUPPORTED_COMPLETION_CONTRACTS = frozenset(
    {TRANSPORT_COMPLETION_CONTRACT, DELIVERY_RECEIPT_COMPLETION_CONTRACT}
)

TASK_CONTRACT_DOMAIN = "familiar-studio.scheduled-task-contract.v1"
TERMINAL_DECISION_DOMAIN = "familiar-studio.terminal-decision.v1"

TRANSPORT_COMPLETED = "completed"
TRANSPORT_FAILED = "failed"
TRANSPORT_UNKNOWN = "unknown"

DECISION_ACCEPTED = "accepted"
DECISION_REJECTED = "rejected"
DECISION_AMBIGUOUS = "ambiguous"
~~~

The frozen value object carries every value required by finalize_run without re-reading mutable task state:

~~~python
@dataclass(frozen=True, slots=True)
class TerminalDecision:
    completion_contract: str
    transport_outcome: str
    decision: str
    reason_codes: tuple[str, ...]
    delivery_receipt_id: str | None
    delivery_request_fingerprint: str | None
    decision_fingerprint: str
~~~

Use these exact public signatures (the behavior below supplies their bodies):

~~~text
validate_completion_contract(value: str) -> str
compute_task_contract_version(task: ScheduledTask) -> str
evaluate_terminal_decision(
    *,
    run_id: str,
    scheduled_at: int,
    completion_contract: str,
    task_contract_version: str,
    transport_outcome: str,
    receipts: Sequence[DeliveryReceipt] = (),
    stale: bool = False,
) -> TerminalDecision
~~~

Both digests serialize UTF-8 JSON using **sort_keys=True**, compact separators, and **ensure_ascii=False**, with the versioned domain as the **domain** field.

The task payload contains exactly: task_id, workspace_id, user_id, prompt, agent_id, workspace, host_id, execution_target, model_override, reasoning_effort, permission_mode, max_cost_usd, rrule, timezone, base_branch, and completion_contract.

The decision payload contains exactly: domain, run_id, scheduled_at, completion_contract, task_contract_version, transport_outcome, decision, ordered reason_codes as a JSON array, and delivery_request_fingerprint. Receipt id is excluded from the hash.

Evaluation order is fail-closed:

1. unsupported contract is ambiguous;
2. unknown transport is ambiguous and ignores receipts;
3. failed transport is ambiguous and ignores receipts;
4. transport.v1 completed is accepted;
5. delivery_receipt.v1 completed applies the approved receipt decision table.

Treat rows as distinct by the pair (receipt.id, receipt.request_fingerprint), so an exact duplicate object in an input sequence counts once while two durable identities are ambiguous. A single receipt is malformed when its id or request_fingerprint is empty, its outcome is unknown, or READY_FOR_HUMAN_MERGE carries any reason code. NOT_READY remains rejected even with an empty receipt-reason tuple.

When **stale=True**, require unknown transport and append STALE_RUN after the base reason before hashing. For a single malformed/READY/NOT_READY receipt, preserve its non-empty id/fingerprint for audit; for missing, multiple, or transport-ignored receipts, bind neither.

- [ ] **Step 5: Run the pure GREEN gate.**

~~~powershell
uv run --group test pytest tests/orchestration/test_terminal_decision.py -q
uv run --group lint ruff check omnigent/orchestration/terminal_decision.py omnigent/entities/scheduled_task.py tests/orchestration/test_terminal_decision.py
~~~

Expected result: all evaluator/canonicalization tests pass and Ruff exits 0.

- [ ] **Step 6: Review and commit only Task 1 paths.**

~~~powershell
git diff --check
git diff -- omnigent/orchestration/terminal_decision.py omnigent/entities/scheduled_task.py tests/orchestration/test_terminal_decision.py
git add omnigent/orchestration/terminal_decision.py omnigent/entities/scheduled_task.py tests/orchestration/test_terminal_decision.py
git commit -m "feat(orchestration): add terminal decision evaluator"
~~~

---

## Task 2: Atomic Persistence and Migration

**Files:**

- Modify: **omnigent/db/db_models.py**
- Create: **omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py**
- Modify: **omnigent/stores/scheduled_task_store/__init__.py**
- Modify: **omnigent/stores/scheduled_task_store/sqlalchemy_store.py**
- Modify: **tests/stores/test_scheduled_task_store.py**
- Create: **tests/db/test_migration_terminal_decision.py**

- [ ] **Step 1: Write the store RED tests.**

Add focused tests proving:

- task create defaults to transport.v1, explicit delivery_receipt.v1 round-trips, update changes only future task state, and unknown values raise ValueError;
- create_run round-trips completion_contract and task_contract_version while all terminal fields begin NULL;
- create_run accepts only a lowercase 64-hex task-contract version or the exact legacy-unversioned.v1 sentinel;
- create_run_intent stamps last_run_at=fired_at and last_run_conversation_id on the workspace-scoped task and inserts exactly one running row with the same conversation_id/fired_at plus completion_contract and task_contract_version;
- create_run_intent returns that persisted running ScheduledTaskRun, never accepts a caller-supplied status, and leaves every terminal field NULL;
- a duplicate-run-id IntegrityError raised after the task stamp is attempted rolls the whole managed transaction back: the prior task stamp/conversation binding and pre-existing run set remain byte-for-byte unchanged, proving the task UPDATE and run INSERT cannot commit separately;
- accepted finalization writes transport, decision, receipt, fingerprint, status=succeeded, error=NULL, and error_code=NULL together;
- rejected finalization projects status=failed and error_code=task_rejected;
- governed ambiguous finalization projects status=failed and error_code=task_decision_ambiguous;
- legacy transport failed/unknown finalization preserves the supplied compatibility error and error_code byte-for-byte while also storing raw transport fields;
- an accepted empty reason tuple persists as JSON [] and returns as (), while historical NULL returns as None;
- reason-code ordering survives JSON serialization;
- a second finalizer returns None and cannot overwrite the first fingerprint;
- two synchronized store instances racing to finalize the same running row yield exactly one non-None winner and the durable row equals that winner;
- workspace scoping applies to finalize_run.

- [ ] **Step 2: Write the migration RED tests.**

Create a database at revision **zd2e3f4a5b6c**, insert one historical terminal run and one historical running run, upgrade to head, then assert:

- existing tasks and both runs read completion_contract=transport.v1;
- the historical running row has task_contract_version=legacy-unversioned.v1;
- the historical terminal row has task_contract_version NULL;
- every historical semantic/transport decision column is NULL;
- scheduled_tasks.completion_contract is non-null with the transport default;
- downgrade to zd2e3f4a5b6c removes only the added columns;
- re-upgrade restores the new shape.

- [ ] **Step 3: Run the persistence RED gate.**

~~~powershell
uv run --group test pytest tests/stores/test_scheduled_task_store.py tests/db/test_migration_terminal_decision.py -q
~~~

Expected result: executed failures identify the missing columns, new store arguments, create_run_intent transaction, and finalize_run. Collection/setup failures remain infrastructure under R-001.

- [ ] **Step 4: Extend only the two existing ORM tables.**

Add ScheduledTask:

- completion_contract: String(32), nullable=False, server_default="transport.v1".

Add ScheduledTaskRun:

- completion_contract: String(32), nullable=False, server_default="transport.v1";
- task_contract_version: String(64), nullable=True;
- transport_outcome: String(16), nullable=True;
- transport_error: CompressedText, nullable=True;
- transport_error_code: String(64), nullable=True;
- task_decision: String(16), nullable=True;
- decision_reason_codes: CompressedText, nullable=True;
- delivery_receipt_id: String(64), nullable=True;
- delivery_request_fingerprint: String(64), nullable=True;
- decision_fingerprint: String(64), nullable=True.

Do not add a table, foreign key, tenancy key, or index.

- [ ] **Step 5: Add the one-head migration.**

Set:

~~~python
revision = "ze3f4a5b6c7d"
down_revision = "zd2e3f4a5b6c"
~~~

Upgrade order:

1. add scheduled_tasks.completion_contract with the transport server default;
2. add the ten scheduled_task_runs columns;
3. set task_contract_version to legacy-unversioned.v1 only where run status is the existing running code 2;
4. leave historical terminal task_contract_version and every semantic decision field NULL.

Downgrade drops the run columns in reverse order through batch_alter_table, then drops the task column. The downgrade must not rewrite any pre-existing column.

- [ ] **Step 6: Extend the store contract and SQL conversion.**

Create/update validate completion_contract through validate_completion_contract. Update uses the existing sentinel so omission means unchanged and explicit null is rejected before SQL.

Extend create_run with keyword defaults that preserve direct legacy callers while the fire path will supply real snapshots:

~~~python
completion_contract: str = "transport.v1"
task_contract_version: str = "legacy-unversioned.v1"
~~~

create_run remains the row writer for failed or skipped outcomes that stop before the intent point. It validates and persists the supplied snapshots but does not replace the pre-effect operation for a dispatched occurrence.

Add this exact abstract and concrete pre-effect operation signature:

~~~text
create_run_intent(
    self,
    run_id: str,
    scheduled_task_id: str,
    scheduled_at: int,
    *,
    conversation_id: str,
    fired_at: int,
    completion_contract: str,
    task_contract_version: str,
) -> ScheduledTaskRun
~~~

Implement it with one **self._session("create_run_intent")** managed transaction under current_workspace_id(): update exactly that workspace-scoped task's last_run_at to fired_at, last_run_conversation_id to conversation_id, and updated_at to now_epoch(), then insert exactly one status="running" run carrying scheduled_at, conversation_id, fired_at, completion_contract, and task_contract_version. Require the task UPDATE to match one row; raise **ValueError("scheduled task not found")** otherwise. Validate the contract/version before mutation. Any task-update, insert, flush, or commit failure escapes the same context so its automatic rollback leaves neither half visible. Do not call update() or create_run() from this method because either call would open a separate transaction.

Decode decision_reason_codes with json.loads only when the column is non-NULL; encode TerminalDecision.reason_codes with compact json.dumps.

Add this exact abstract and concrete operation signature:

~~~text
finalize_run(
    self,
    run_id: str,
    *,
    decision: TerminalDecision,
    finished_at: int,
    transport_error: str | None = None,
    transport_error_code: str | None = None,
) -> ScheduledTaskRun | None
~~~

The SQL implementation must issue one conditional UPDATE constrained by workspace_id, run id, and encoded running status. It writes every terminal column plus status/error/error_code in that transaction, checks rowcount, then reads the updated row in the same managed session. Do not implement read-then-mutate ORM logic for this method.

Compatibility projection:

- accepted → succeeded, NULL error, NULL error_code;
- rejected → failed, bounded semantic error, task_rejected;
- delivery_receipt.v1 ambiguous → failed, bounded semantic error, task_decision_ambiguous;
- transport.v1 ambiguous → failed and the supplied legacy error/error_code unchanged.

For rejected/governed-ambiguous runs, build the compatibility error deterministically as **scheduled task decision {decision}**, append **: {comma-joined ordered reason codes}** when reasons exist, and slice the final string to 512 characters. The structured JSON reason array remains authoritative.

Keep update_run for compatibility with existing direct callers, but remove every semantic production use in Task 3.

- [ ] **Step 7: Run the persistence GREEN gate.**

~~~powershell
uv run --group test pytest tests/stores/test_scheduled_task_store.py tests/db/test_migration_terminal_decision.py -q
uv run --group lint ruff check omnigent/db/db_models.py omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py omnigent/stores/scheduled_task_store tests/stores/test_scheduled_task_store.py tests/db/test_migration_terminal_decision.py
~~~

Expected result: store intent atomicity/rollback, migration, downgrade/re-upgrade, finalization idempotency/race, and Ruff gates pass.

- [ ] **Step 8: Review and commit only Task 2 paths.**

~~~powershell
git diff --check
git add omnigent/db/db_models.py omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py omnigent/stores/scheduled_task_store/__init__.py omnigent/stores/scheduled_task_store/sqlalchemy_store.py tests/stores/test_scheduled_task_store.py tests/db/test_migration_terminal_decision.py
git commit -m "feat(scheduler): persist atomic terminal decisions"
~~~

---

## Task 3: Fire Snapshot, Event Completion, and Lazy Recovery

**Files:**

- Modify: **omnigent/server/scheduled/fire.py**
- Modify: **omnigent/server/session_live_state.py**
- Modify: **omnigent/server/scheduled/run_reconciler.py**
- Modify: **omnigent/server/app.py**
- Modify: **tests/server/scheduled/test_fire.py**
- Modify: **tests/server/test_session_live_state.py**
- Modify: **tests/server/scheduled/test_run_reconciler.py**
- Modify: **tests/server/integration/test_scheduled_tasks_routes.py**
- Verify unchanged: **tests/server/scheduled/test_scheduler_catch_up.py::test_second_start_after_a_catch_up_does_not_replay_it**

- [ ] **Step 1: Write fire-time snapshot RED tests.**

Extend the fire fake with create_run_intent and finalize_run, while retaining create_run for pre-intent failures/skips. Assert that failed-before-intent and skipped occurrences use create_run with the task completion contract and a lowercase 64-hex task-contract version and do not fabricate transport or semantic decision fields.

Add an explicit order test whose dispatch spy synchronously observes, before dispatch is allowed to return:

- one and only one running intent row already exists for the conversation;
- its completion_contract and task_contract_version snapshots are populated;
- the task's last_run_at and last_run_conversation_id stamp is already visible;
- create_run was not called for that running occurrence.

Add a fast-terminal test where dispatch immediately emits the existing terminal status path and prove completion lookup finds and finalizes the pre-created row. Add one dispatch-exception test proving the evaluator receives transport_outcome="failed" with no receipts and finalize_run updates that same run id using transport_error="runner launch/dispatch failed" and transport_error_code="launch_failed"; no second run row is created. Add a successful-dispatch assertion that neither create_run nor create_run_intent is called a second time. Fire once, mutate the task definition, and prove the already-created run snapshot does not change.

- [ ] **Step 2: Write event-completion RED tests.**

Update the scheduled-run fake so get_running_run_by_conversation returns id, scheduled_at, completion_contract, and task_contract_version and so finalize_run records the full TerminalDecision.

Add exact cases:

- legacy succeeded hint → completed/accepted without receipt lookup;
- governed succeeded hint + one READY receipt → succeeded/accepted;
- governed succeeded hint + NOT_READY → failed/rejected with ordered reasons;
- governed succeeded hint + zero receipts → failed/ambiguous;
- governed succeeded hint + multiple receipts → failed/ambiguous;
- failed hint + READY receipt → failed/ambiguous and receipt lookup is skipped;
- delivery receipt lookup is called exactly once for a governed completed turn;
- receipt-store exception or missing configured receipt store leaves the run running and never treats storage unavailability as an empty list;
- interactive conversation with no running scheduled run remains the cheap lookup-only no-op;
- duplicate terminal frames call finalization at most once;
- the copied workspace context reaches lookup, receipt query, and finalize.
- a winning finalization emits one bounded structured decision log, and a reconciler/event race whose conditional finalize loses emits finalization_won=false; neither record contains prompt, receipt evidence payload, credential, or transcript content.

- [ ] **Step 3: Write recovery RED tests.**

Change the reconciler fake to expose run contract/version and finalize_run. Assert:

- a young running row is untouched;
- a stale row finalizes with transport_outcome=unknown, decision=ambiguous, reasons exactly (TRANSPORT_OUTCOME_UNKNOWN, STALE_RUN), raw error_code=incomplete, and no redispatch;
- a transport.v1 stale row preserves compatibility error_code=incomplete;
- a delivery_receipt.v1 stale row projects compatibility error_code=task_decision_ambiguous while raw transport_error_code remains incomplete;
- an already-terminal or racing row cannot be overwritten.
- the existing catch-up invariant test remains GREEN: after a fire has stamped last_run_at, a scheduler stop/start does not dispatch the occurrence again.

- [ ] **Step 4: Write real-store event integration RED tests.**

In the scheduled-routes integration fixture, wire SqlAlchemyDeliveryReceiptStore through create_app. Seed governed running runs with real snapshots and append real DeliveryReceipt objects. Drive the unchanged _publish_status seam and assert the durable rows for READY, NOT_READY, missing, multiple, and failed-transport cases. Include a dispatch callback that produces a terminal frame immediately and prove the already-committed intent row is found. Retain the existing legacy transport integration cases.

- [ ] **Step 5: Run the runtime RED gate.**

~~~powershell
uv run --group test pytest tests/server/scheduled/test_fire.py tests/server/test_session_live_state.py tests/server/scheduled/test_run_reconciler.py tests/server/integration/test_scheduled_tasks_routes.py tests/server/scheduled/test_scheduler_catch_up.py::test_second_start_after_a_catch_up_does_not_replay_it -q
~~~

Expected result: executed focused failures point to absent atomic intent/order behavior, snapshot arguments, receipt-store wiring, evaluator calls, and finalize_run use; the pre-existing catch-up invariant remains GREEN.

- [ ] **Step 6: Persist the running intent after grant and before dispatch.**

For failures/skips that return before the intent point, keep _record_run_sync and existing create_run: compute task_contract_version from the passed task object and pass both snapshot fields before writing that terminal row.

For a launchable occurrence, after session creation, cost-budget attachment, and successful owner grant—but before calling dispatch—compute completion_contract and task_contract_version from the immutable task object, generate one run id and fired_at, and call create_run_intent with the exact Task 2 signature. Do not re-read mutable task state. Dispatch may be invoked only after that transaction returns the running row, so a fast terminal frame can resolve it and a crash after dispatch cannot erase the occurrence stamp.

If dispatch raises, call evaluate_terminal_decision for that same run id/scheduled_at/snapshots with transport_outcome="failed" and no receipts, then call finalize_run on that same row with the legacy launch error/code. For transport.v1, the compatibility error/code remain byte-for-byte legacy values; for delivery_receipt.v1, the approved ambiguous compatibility projection applies while raw transport_error/raw transport_error_code preserve those launch values. Never call _record_run/create_run for this exception. After successful dispatch, log the launch and make no second run-create call.

- [ ] **Step 7: Reinterpret the existing status hint inside session_live_state.**

Extend configure to this exact signature:

~~~text
configure(
    store: ConversationStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    delivery_receipt_store: DeliveryReceiptStore | None = None,
) -> None
~~~

On the existing ordered worker:

1. resolve the running run by conversation id;
2. map succeeded to completed and failed to failed;
3. for delivery_receipt.v1 + completed only, call list_for_parent(conversation_id) once;
4. evaluate using only the run snapshot and returned immutable receipts;
5. atomically finalize the run.

If receipt lookup cannot be performed, raise inside the worker so its existing failure handler logs and drops the write; leave the run running for lazy recovery. Do not convert unavailable storage to an empty sequence.

After finalize_run returns, emit one INFO record whose structured extras are limited to workspace_id, scheduled_task_id, run_id, conversation_id, completion_contract, task_contract_version, transport_outcome, task_decision, decision_reason_codes, decision_fingerprint, delivery_receipt_id, delivery_request_fingerprint, and finalization_won. Do not log task prompts, receipt evidence objects, credentials, raw transport errors, or transcripts.

Update create_app to pass its existing delivery_receipt_store into configure. Leave _publish_status byte-for-byte unchanged.

- [ ] **Step 8: Convert stale recovery to a semantic finalizer.**

For each stale running run, call evaluate_terminal_decision with transport_outcome=unknown, no receipts, and stale=True, then call finalize_run with the existing bounded stale message and raw error_code=incomplete. Emit the same bounded structured fields with conversation_id from the run and finalization_won from the return value. Keep the six-hour threshold, fired_at fallback, read-path invocation, conditional winner behavior, and absence of startup/poll work unchanged.

- [ ] **Step 9: Run the runtime GREEN gate.**

~~~powershell
uv run --group test pytest tests/server/scheduled/test_fire.py tests/server/test_session_live_state.py tests/server/scheduled/test_run_reconciler.py tests/server/integration/test_scheduled_tasks_routes.py tests/server/scheduled/test_scheduler_catch_up.py::test_second_start_after_a_catch_up_does_not_replay_it -q
uv run --group lint ruff check omnigent/server/scheduled/fire.py omnigent/server/session_live_state.py omnigent/server/scheduled/run_reconciler.py omnigent/server/app.py tests/server/scheduled/test_fire.py tests/server/test_session_live_state.py tests/server/scheduled/test_run_reconciler.py tests/server/integration/test_scheduled_tasks_routes.py
~~~

Expected result: pre-effect order/fast-completion/dispatch-failure, event, recovery, real-store integration, no-redispatch catch-up, and Ruff gates pass.

- [ ] **Step 10: Prove forbidden paths and architectures are absent, then commit.**

~~~powershell
git diff --name-only
git diff -- omnigent/server/routes/_sessions/helpers.py
git diff --exit-code -- tests/server/scheduled/test_scheduler_catch_up.py
git diff --check
git add omnigent/server/scheduled/fire.py omnigent/server/session_live_state.py omnigent/server/scheduled/run_reconciler.py omnigent/server/app.py tests/server/scheduled/test_fire.py tests/server/test_session_live_state.py tests/server/scheduled/test_run_reconciler.py tests/server/integration/test_scheduled_tasks_routes.py
git commit -m "feat(scheduler): enforce completion contracts"
~~~

The helper and catch-up-test diffs must be empty. Task 3 must prove that the durable intent and last_run_at stamp exist before dispatch, that dispatch success/failure never inserts a second row, and that restart catch-up cannot redispatch the occurrence; it must not create a migration, table, scheduler, poller, retry path, or startup sweep.

---

## Task 4: REST, Agent Tools, and Generator-last OpenAPI

**Hard ownership gate:** Tasks 1-3 remain sequentially executable after the amended preflight receives independent APPROVE and each task gets its fresh exact-path transfer. Do not edit any Task 4 path—not even a RED test or generated artifact—until the freshest applicable LANES row (1) explicitly releases/transfers **omnigent/runner/tool_dispatch.py** from the then-current active owner to the Task 4 writer, and (2) explicitly supersedes the stale **FS-LEARN-RESEARCH-03** claim on **omnigent/server/routes/scheduled_tasks.py** and **tests/server/integration/test_scheduled_tasks_routes.py**. At P0.2 review time, that active owner is **FS-REAL-TASK-WORKERS-01**; **FS-STOP-ACK-CLIENTS-20260831** is completed/transferred and is not the current release authority. If ownership changes later, the freshest applicable LANES row governs. Clean/equivalent artifacts, ancestor commits, or a completed historical lane are not a lease release.

**Files:**

- Modify: **omnigent/server/routes/scheduled_tasks.py**
- Modify: **omnigent/tools/builtins/scheduled_tasks.py**
- Modify: **omnigent/runner/tool_dispatch.py**
- Modify: **tests/server/integration/test_scheduled_tasks_routes.py**
- Modify: **tests/runner/test_scheduled_task_tool_dispatch.py**
- Modify: **scripts/dump_openapi.py**
- Modify: **tests/server/test_openapi_drift.py**
- Modify: **openapi.json**

- [ ] **Step 1: Write REST/tool RED tests.**

REST cases:

- create with no field returns completion_contract=transport.v1;
- create with delivery_receipt.v1 round-trips through create, list, detail, and subsequent update;
- PATCH affects future task state while prior run history keeps its snapshot;
- unsupported create/update values use the existing Pydantic validation-error shape;
- explicit null on PATCH is rejected;
- run history exposes completion_contract, task_contract_version, transport_outcome, transport_error_code, task_decision, decision_reason_codes, delivery_receipt_id, delivery_request_fingerprint, and decision_fingerprint;
- historical NULL semantic fields serialize as null and accepted empty reasons serialize as [].

Tool/dispatch cases:

- create and update schemas contain completion_contract with enum values transport.v1 and delivery_receipt.v1;
- dispatch forwards the field for both tools;
- omission remains backward compatible.

Generator-presence RED in tests/server/test_openapi_drift.py:

- generate_spec() contains /v1/scheduled-tasks and /v1/scheduled-tasks/{scheduled_task_id};
- components.schemas contains CreateScheduledTaskRequest and UpdateScheduledTaskRequest;
- each request schema has a completion_contract property whose direct or anyOf/oneOf enum values are exactly {"transport.v1", "delivery_receipt.v1"};
- the create property defaults to transport.v1.

Name the test **test_generated_openapi_includes_scheduled_task_routes_and_completion_contract**. This is a separate presence assertion in addition to byte-for-byte drift, so a generator that omits the conditional router cannot pass merely because openapi.json omits it too.

- [ ] **Step 2: Run the API/tool RED gate.**

~~~powershell
uv run --group test pytest tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py tests/server/test_openapi_drift.py::test_generated_openapi_includes_scheduled_task_routes_and_completion_contract -q
~~~

Expected result: executed assertions fail on the absent public field/schema/output and on missing scheduled-task routes in generated OpenAPI; collection/setup failure is not RED.

- [ ] **Step 3: Add the REST contract.**

Use a Pydantic Literal for the two supported values:

- CreateScheduledTaskRequest defaults completion_contract to transport.v1.
- UpdateScheduledTaskRequest accepts omission or a supported value and rejects explicit null in its existing after-validator.
- The create handler passes the field to store.create.
- The update handler already uses model_dump(exclude_unset=True); allow the validated field to flow through that exact path.
- _to_response returns the task field.
- _run_to_response returns the nine bounded terminal fields listed in Step 1 while continuing to exclude free-text error and transport_error blobs.

- [ ] **Step 4: Add the agent-tool contract and dispatch allowlists.**

Add one completion_contract property with the exact two-value enum and transport.v1 default to SysScheduledTaskCreateTool. Add the same optional property to SysScheduledTaskUpdateTool. Add the field to both _SCHEDULED_TASK_CREATE_FIELDS and _SCHEDULED_TASK_UPDATE_FIELDS; do not change unrelated allowlist omissions.

- [ ] **Step 5: Mount the existing scheduled-task store in the OpenAPI generator.**

Inside _build_app_with_stub_stores, import **SqlAlchemyScheduledTaskStore** from **omnigent.stores.scheduled_task_store.sqlalchemy_store**, instantiate exactly one **scheduled_task_store = SqlAlchemyScheduledTaskStore(db_uri)**, and pass that same object as **scheduled_task_store=scheduled_task_store** to the existing create_app call. Reuse db_uri alongside the other generator stores. Do not instantiate a second scheduled-task store or add another app/runtime/store path.

- [ ] **Step 6: Run focused GREEN before generating OpenAPI.**

~~~powershell
uv run --group test pytest tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py tests/server/test_openapi_drift.py::test_generated_openapi_includes_scheduled_task_routes_and_completion_contract -q
uv run --group lint ruff check omnigent/server/routes/scheduled_tasks.py omnigent/tools/builtins/scheduled_tasks.py omnigent/runner/tool_dispatch.py scripts/dump_openapi.py tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py tests/server/test_openapi_drift.py
~~~

Expected result: REST/tool behavior, generated route/schema presence, and Ruff pass while openapi.json is still untouched. The byte-for-byte drift test is intentionally deferred until regeneration.

- [ ] **Step 7: Regenerate OpenAPI last and verify drift.**

~~~powershell
uv run --group test python scripts/dump_openapi.py
uv run --group test pytest tests/server/test_openapi_drift.py -q
uv run --group test python scripts/dump_openapi.py --check
~~~

Inspect the generated diff and confirm it now includes the scheduled-task paths plus the accepted request/response schema changes; the presence test and byte-for-byte drift test must both pass.

- [ ] **Step 8: Audit scope and commit only Task 4 paths.**

~~~powershell
git diff --name-only
git diff -- omnigent/server/routes/scheduled_tasks.py omnigent/tools/builtins/scheduled_tasks.py omnigent/runner/tool_dispatch.py tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py scripts/dump_openapi.py tests/server/test_openapi_drift.py openapi.json
git diff --check
git add omnigent/server/routes/scheduled_tasks.py omnigent/tools/builtins/scheduled_tasks.py omnigent/runner/tool_dispatch.py tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py scripts/dump_openapi.py tests/server/test_openapi_drift.py openapi.json
git commit -m "feat(api): expose scheduled task completion contracts"
~~~

The name-only output must contain exactly these eight Task 4 paths. The generator, presence test, and generated artifact are one generator-last unit; do not stage an omitted-router openapi.json.

---

## Task 5: Candidate Verification and Independent Handoff

**Files:** Read-only review of the exact Task 1–4 commit range. A blocking finding returns to the single owner as a separately bounded fix with its own RED/GREEN evidence.

- [ ] **Step 1: Run the complete focused candidate gate locally.**

~~~powershell
uv run --group test pytest tests/orchestration/test_terminal_decision.py tests/stores/test_scheduled_task_store.py tests/db/test_migration_terminal_decision.py tests/server/scheduled/test_fire.py tests/server/test_session_live_state.py tests/server/scheduled/test_run_reconciler.py tests/server/scheduled/test_scheduler_catch_up.py::test_second_start_after_a_catch_up_does_not_replay_it tests/server/integration/test_scheduled_tasks_routes.py tests/runner/test_scheduled_task_tool_dispatch.py tests/server/test_openapi_drift.py -q
~~~

Report the exact command, exit code, and collected/passed/failed counts. Do not summarize a collection or infrastructure failure as product GREEN.

- [ ] **Step 2: Run changed-path quality gates.**

~~~powershell
uv run --group lint ruff check omnigent/orchestration/terminal_decision.py omnigent/entities/scheduled_task.py omnigent/db/db_models.py omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py omnigent/stores/scheduled_task_store omnigent/server/scheduled/fire.py omnigent/server/session_live_state.py omnigent/server/scheduled/run_reconciler.py omnigent/server/app.py omnigent/server/routes/scheduled_tasks.py omnigent/tools/builtins/scheduled_tasks.py omnigent/runner/tool_dispatch.py scripts/dump_openapi.py tests/server/test_openapi_drift.py tests/server/scheduled/test_scheduler_catch_up.py
uv run --group lint pyrefly check omnigent/orchestration/terminal_decision.py omnigent/entities/scheduled_task.py omnigent/stores/scheduled_task_store omnigent/server/scheduled/fire.py omnigent/server/session_live_state.py omnigent/server/scheduled/run_reconciler.py omnigent/server/routes/scheduled_tasks.py
git diff --check 753e37e5b885d9341bb55390a854ccb23759d38b..HEAD
~~~

Record focused Pyrefly evidence separately from any unrelated full-repository Windows baseline.

- [ ] **Step 3: Audit architectural invariants from the exact range.**

Run the exact scope/evidence audits, including every path added by amendment P0.1:

~~~powershell
git diff --name-only 753e37e5b885d9341bb55390a854ccb23759d38b..HEAD
git diff --name-only 753e37e5b885d9341bb55390a854ccb23759d38b..HEAD -- scripts/dump_openapi.py tests/server/test_openapi_drift.py openapi.json
git diff --exit-code 753e37e5b885d9341bb55390a854ccb23759d38b..HEAD -- tests/server/scheduled/test_scheduler_catch_up.py
git diff --exit-code 753e37e5b885d9341bb55390a854ccb23759d38b..HEAD -- omnigent/server/routes/_sessions/helpers.py
rg -n '"/v1/scheduled-tasks|CreateScheduledTaskRequest|UpdateScheduledTaskRequest|completion_contract|transport.v1|delivery_receipt.v1' openapi.json
~~~

The two exit-code audits must return 0: the catch-up invariant is consumed unchanged and the forbidden helper remains untouched. The generator/test/artifact name-only audit must return all three paths, and the OpenAPI presence scan must return the scheduled route plus both request schemas/contracts.

Confirm:

- only the two existing scheduled-task tables changed;
- no new runtime/scheduler/store/table/poller/startup sweep exists;
- _publish_status and omnigent/server/routes/_sessions/helpers.py are unchanged;
- no code treats READY_FOR_HUMAN_MERGE as merge/runtime/LIVE proof;
- decision logs contain only the approved identifiers, contract/decision fields, receipt references, and finalization_won flag;
- no live tasks were updated and default behavior remains transport.v1;
- every running fire path commits one workspace-scoped create_run_intent with a real task-contract SHA, conversation binding, and last_run_at stamp before dispatch;
- a fast terminal frame finds that row, dispatch failure finalizes that same row with raw launch error/code, and neither successful nor failed dispatch creates a second run;
- every semantic production transition uses finalize_run, not update_run;
- missing, contradictory, failed, or unavailable governed evidence cannot yield succeeded;
- duplicate/recovery paths never redispatch an occurrence, and the existing restart catch-up invariant remains GREEN;
- dump_openapi creates one SqlAlchemyScheduledTaskStore and the generated artifact cannot omit its conditional routes while the presence test passes.

- [ ] **Step 4: Produce immutable candidate evidence.**

Record branch, base SHA, four task commit SHAs, clean/scoped status, changed paths, bytes/lines/SHA-256 for the spec and plan, focused test counts, lint/type results, and the explicit absence of install/merge/push/LIVE-RUN proof.

- [ ] **Step 5: Obtain independent exact-artifact review.**

Give a different agent/model family the immutable commit range, approved spec, this plan, exact test receipts, and acceptance criteria. Reviewer stays read-only and returns APPROVE or blocking findings with exact file/line evidence.

- [ ] **Step 6: Stop at the integration boundary.**

If review APPROVES, update the lane receipt and ask for a separate integration decision. Do not run the full suite locally, publish to the mirror, merge, push, install, restart, release, or claim LIVE-RUN without that authority.

## Acceptance Cross-check

The candidate may be handed to integration only when all eight approved criteria are evidenced:

1. every new firing stores an immutable completion contract and task-contract version, and every dispatchable firing commits its running intent plus occurrence stamp before dispatch;
2. pure deterministic code is the only semantic decision maker;
3. transport, evidence binding, decision, fingerprint, and compatibility projection commit atomically once;
4. missing or contradictory governed evidence cannot produce succeeded;
5. crashes and duplicate events neither redispatch nor overwrite the first durable decision; restart catch-up observes the pre-effect last_run_at stamp and cannot replay that occurrence;
6. legacy/default tasks remain explicitly compatible through transport.v1;
7. API/run history separates transport outcome, semantic decision, and evidence references, and generated OpenAPI contains the conditional scheduled-task routes plus both completion-contract request enums;
8. no second runtime, store, scheduler, or hidden authority path was introduced.
