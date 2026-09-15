# Durable Project Runtime Slice A Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver an independently testable Slice A for durable Project runs: pure two-item compilation and Runtime Reachability evaluation, the six-table same-database control plane, replay-safe/CAS persistence, and owner-scoped create/read/event routes exercised through a fake compile-and-wake port.

**Architecture:** Add a thin control plane beside the existing `TeamBlueprint`, Project, conversation, and DeliveryReceipt seams. The API authorizes the owner and parent session, checks the scoped idempotency key before resolving any mutable binding, persists the compiled run plus its first two events atomically, and only then emits a best-effort wake signal. Slice A deliberately does not compose a real launcher, scheduled runner, terminal hook, reconciler, or production CLI dependency; those remain Slice B work.

**Tech Stack:** Python 3.12, frozen dataclasses and `StrEnum`, FastAPI/Pydantic v2, SQLAlchemy 2, Alembic, SQLite-focused pytest, Ruff, Pyrefly, checked-in OpenAPI JSON, public mirror CI.

**Spec:** [`docs/superpowers/specs/2026-09-01-durable-project-runtime-reachability-design.md`](../specs/2026-09-01-durable-project-runtime-reachability-design.md)

## Global Constraints

- Scope is Slice A in Sections 18 and 19 of the approved spec. Do not add `SessionLaunchService`, `ProjectRunReconciler`, `ProjectRunTerminalObserver`, native terminal endpoints, runner reconnect behavior, scheduled-task adapters, DeliveryReceipt linking routes, real producer/reviewer dispatch, install, merge, push, release, or `LIVE-RUN`.
- Start only after the user selects an execution mode and coordination creates a fresh implementation lane/worktree. The design worktree `D:\FS-worktrees\project-runtime-design-20260901` remains documentation-only.
- Before any product mutation, reread `STAGE.md`, `OMNIGENT-PLAN.md`, `METRIC.md`, the current `LANES.md` rows, and the approved architecture/spec. Stop before edit if any exact file below is owned by another active lane or if a broad `omnigent/orchestration/**`, `omnigent/server/**`, `omnigent/db/**`, or `openapi.json` lock has not been explicitly released/transferred.
- `FS-TERMINAL-DECISION-01` currently reserves `omnigent/db/db_models.py`, `omnigent/server/app.py`, `openapi.json`, and revision `ze3f4a5b6c7d`. Schema work in this plan requires an accepted baseline that already contains `omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py` as the sole Alembic head. The Slice A revision is exactly `zf4a5b6c7d8e` with `down_revision = "ze3f4a5b6c7d"`. If that condition is false, amend and independently re-review this plan; do not choose a new head ad hoc.
- The implementation branch is `codex/fs-project-runtime-slice-a-01` in `D:\FS-worktrees\project-runtime-slice-a-20260901`, based on the accepted integration SHA recorded in the fresh lane. One mutating owner works there; every reviewer is read-only and receives the exact commit/diff plus this acceptance contract.
- Fail closed when available RAM is below 2 GiB, C: free space is below 4 GiB, D: free space is below 6 GiB, the worktree is dirty before the first task, or two resource probes five seconds apart are not both above the thresholds.
- Run only focused tests locally. The full suite runs through `RavenFS2/familiar-studio-ci` after the final candidate commit, with baseline comparison for the six known `tests/host/test_cli_host.py` daemon failures.
- Store timestamps as integer server epochs, UUID-like identities as bare 32-hex strings, JSON with UTF-8/sorted keys/compact separators, and digests as lowercase SHA-256. Never persist raw `Idempotency-Key`, credentials, environment values, hidden reasoning, full prompts in events, or result text in API projections.
- Treat source writes, focused test proof, mirror proof, installed-runtime proof, and `LIVE-RUN` as separate evidence classes. Slice A may claim only source/focused-test/mirror evidence.
- Every task follows RED → minimal GREEN → focused lint/type gate → exact commit. Do not hide infrastructure failures or baseline failures inside a passing summary.

---

## Exact Codebase Map

| Responsibility | Existing seam | Slice A files |
|---|---|---|
| Pure blueprint/runtime contract | `omnigent/orchestration/team_blueprint.py`; `omnigent/entities/delivery_receipt.py` provider resolver | Create `omnigent/orchestration/project_run.py`; modify `omnigent/entities/delivery_receipt.py`; create `tests/orchestration/test_project_run.py`; modify `tests/stores/test_delivery_receipt_store.py` |
| Domain projection | `omnigent/entities/project.py`; `omnigent/cloud_execution/workflow_models.py` | Create `omnigent/entities/project_run.py`; modify `omnigent/entities/__init__.py` |
| Relational schema | `omnigent/db/db_models.py`; accepted Alembic head `ze3f4a5b6c7d` | Modify `omnigent/db/db_models.py`; create `omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py`; create `tests/db/test_migration_project_runs.py`; modify `tests/db/test_db_models.py` |
| Durable store | `omnigent/cloud_execution/workflow_store.py`; Project deletion contract | Create `omnigent/stores/project_run_store/__init__.py`; create `omnigent/stores/project_run_store/sqlalchemy_store.py`; create `tests/stores/test_project_run_store.py`; modify `omnigent/stores/project_store/sqlalchemy_store.py`; modify `tests/stores/test_project_store.py` |
| Create coordination seam | FastAPI dependency injection in `omnigent/server/app.py` | Create `omnigent/server/project_run_service.py`; create `tests/server/test_project_run_service.py` |
| Owner-scoped API | `omnigent/server/routes/projects.py`; `omnigent/server/routes/cloud_workflows.py`; delivery-receipt session permission checks | Create `omnigent/server/schemas_project_runs.py`; create `omnigent/server/routes/project_runs.py`; modify `omnigent/server/app.py`; create `tests/server/routes/test_project_runs.py` |
| Published schema | `scripts/dump_openapi.py`; `tests/server/test_openapi_drift.py` | Modify `scripts/dump_openapi.py`; modify `openapi.json`; verify existing `tests/server/test_openapi_drift.py` without editing it |

Dependency DAG:

```text
Execution Gate
    |
    v
Pure Contract and Gate
    |
    v
Entities and Six-Table Migration
    |
    +-------------------+
    v                   v
Create/Replay Store   CAS/Event/Lease Store
    \                   /
     v                 v
       Create Service
             |
             v
       Routes and OpenAPI
             |
             v
  Focused Gates and Independent Review
```

## Task 0: Establish the Execution and Ownership Gate

**Files:**

- Read: `D:\Raven CLI\STAGE.md`
- Read: `D:\Raven CLI\OMNIGENT-PLAN.md`
- Read: `D:\Raven CLI\METRIC.md`
- Read/modify only the new implementation row: `D:\Raven CLI\LANES.md`
- Read: `D:\Raven CLI\kimi-sessions\stability-dogfood\docs\superpowers\specs\2026-08-03-universal-multimodel-team-orchestration-design.md`
- Read: `docs/superpowers/specs/2026-09-01-durable-project-runtime-reachability-design.md`
- Read: this plan

- [ ] **Step 1: Prove the accepted source and migration baseline.**

Run from `C:\FamiliarStudio-build`:

```powershell
git status --short
git branch --show-current
git rev-parse HEAD
Test-Path omnigent/db/migrations/versions/ze3f4a5b6c7d_add_scheduled_task_terminal_decision.py
uv run alembic -c omnigent/db/alembic.ini heads
```

Expected: the canonical checkout is clean; the branch and HEAD equal the accepted integration baseline recorded in `LANES.md`; the `Test-Path` result is `True`; Alembic reports only `ze3f4a5b6c7d (head)`. Any other result blocks this plan before product edits.

- [ ] **Step 2: Prove resource stability twice.**

```powershell
$sliceAOs = Get-CimInstance Win32_OperatingSystem
$sliceARam1 = [math]::Round($sliceAOs.FreePhysicalMemory / 1MB, 3)
$sliceAC1 = [math]::Round((Get-PSDrive C).Free / 1GB, 3)
$sliceAD1 = [math]::Round((Get-PSDrive D).Free / 1GB, 3)
Start-Sleep -Seconds 5
$sliceAOs = Get-CimInstance Win32_OperatingSystem
$sliceARam2 = [math]::Round($sliceAOs.FreePhysicalMemory / 1MB, 3)
$sliceAC2 = [math]::Round((Get-PSDrive C).Free / 1GB, 3)
$sliceAD2 = [math]::Round((Get-PSDrive D).Free / 1GB, 3)
[pscustomobject]@{RamGiB1=$sliceARam1; RamGiB2=$sliceARam2; CFreeGiB1=$sliceAC1; CFreeGiB2=$sliceAC2; DFreeGiB1=$sliceAD1; DFreeGiB2=$sliceAD2}
```

Expected: both RAM values are at least 2.000, both C: values at least 4.000, and both D: values at least 6.000.

- [ ] **Step 3: Reserve one implementation owner and exact paths.**

Create/update one `FS-PROJECT-RUNTIME-SLICE-A-01` row containing the accepted base SHA, worktree, branch, exact file list from the codebase map, user-selected execution mode, explicit exclusions, and independent reviewer contract. Freshly search every active row for each exact file and each broad parent scope.

```powershell
rg -n 'FS-PROJECT-RUNTIME-SLICE-A-01|project_run|db_models.py|project_store/sqlalchemy_store.py|server/app.py|dump_openapi.py|openapi.json|omnigent/orchestration/\*\*|omnigent/server/\*\*|omnigent/db/\*\*' D:\Raven CLI\LANES.md
```

Expected: one new implementation owner and no unreleased overlap. A collision is a stop-before-edit condition, not a reason to narrow silently.

- [ ] **Step 4: Create and verify the isolated worktree.**

Capture the accepted SHA, then create the exact branch/worktree only if neither exists:

```powershell
$sliceABase = git -C C:\FamiliarStudio-build rev-parse HEAD
git -C C:\FamiliarStudio-build worktree add D:\FS-worktrees\project-runtime-slice-a-20260901 -b codex/fs-project-runtime-slice-a-01 $sliceABase
git -C D:\FS-worktrees\project-runtime-slice-a-20260901 status --short
git -C D:\FS-worktrees\project-runtime-slice-a-20260901 rev-parse HEAD
```

Expected: clean worktree at exactly `$sliceABase`. If the worktree or branch already exists, inspect it and coordinate ownership; do not delete or overwrite it.

## Task 1: Add the Pure Compile Contract and Runtime Reachability Gate

**Files:**

- Create: `omnigent/orchestration/project_run.py`
- Create: `tests/orchestration/test_project_run.py`
- Modify: `omnigent/entities/delivery_receipt.py`
- Modify: `tests/stores/test_delivery_receipt_store.py`

- [ ] **Step 1: Write the provider-normalization and topology RED tests.**

Tests must construct an exact v1 `TeamBlueprint` with two `MUTATION_NONE` seats and this logical input:

```python
ProjectWorkItemSpec(
    item_key="producer",
    kind=ProjectWorkItemKind.PRODUCER,
    agent_name="producer-agent",
    prompt="Produce a bounded analysis.",
    dependencies=(),
)
ProjectWorkItemSpec(
    item_key="reviewer",
    kind=ProjectWorkItemKind.REVIEWER,
    agent_name="reviewer-agent",
    prompt="Review the producer result.",
    dependencies=("producer",),
)
```

Cover the valid case and separate failures for item count, duplicate key, unknown kind, unknown agent, missing dependency, self-dependency, cycle, extra edge, wrong/missing `ReviewBinding`, mutating seat, empty/over-32-KiB UTF-8 prompt, unknown declared family, and same normalized family. Add resolver assertions that `anthropic`/`claude` normalize to `claude`, `openai`/`gpt`/`codex` normalize to `openai`, and `gemini`, `glm`, `kimi`, `grok`, `qwen`, and `deepseek` retain their vendor token.

Run:

```powershell
uv run --group test pytest tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py -q
```

Expected RED: import failure for `omnigent.orchestration.project_run` or missing new symbols; existing delivery-receipt tests remain collected.

- [ ] **Step 2: Implement immutable types and canonical hashing.**

Use these public signatures; additional helpers stay private:

```python
class ProjectWorkItemKind(StrEnum):
    PRODUCER = "producer"
    REVIEWER = "reviewer"

@dataclass(frozen=True, slots=True)
class ProjectWorkItemSpec:
    item_key: str
    kind: ProjectWorkItemKind
    agent_name: str
    prompt: str = field(repr=False)
    dependencies: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class ProjectRunActionAdapterReceipt:
    action_class: str
    adapter_id: str
    adapter_version: int
    contract_digest: str

@dataclass(frozen=True, slots=True)
class ProjectRunRecoveryFenceReceipt:
    adapter_id: str
    adapter_version: int
    contract_digest: str

@dataclass(frozen=True, slots=True)
class ProjectRunTerminalAuthorityReceipt:
    authority_kind: str
    adapter_id: str
    adapter_version: int
    contract_digest: str

@dataclass(frozen=True, slots=True)
class ProjectRunCapabilityRegistrySnapshot:
    action_receipts: tuple[ProjectRunActionAdapterReceipt, ...]
    recovery_fence_receipts: tuple[ProjectRunRecoveryFenceReceipt, ...]
    terminal_authority_receipts: tuple[ProjectRunTerminalAuthorityReceipt, ...]

@dataclass(frozen=True, slots=True)
class ProjectWorkItemBinding:
    item_key: str
    agent_id: str
    agent_version: int
    agent_bundle_location: str
    harness: str
    host_id: str
    workspace: str
    action_receipts: tuple[ProjectRunActionAdapterReceipt, ...]
    recovery_fence_receipt: ProjectRunRecoveryFenceReceipt
    terminal_authority_receipt: ProjectRunTerminalAuthorityReceipt

@dataclass(frozen=True, slots=True)
class ProjectRunCompileContext:
    workspace_id: int
    run_id: str
    project_id: str
    parent_conversation_id: str

@dataclass(frozen=True, slots=True)
class CompiledProjectWorkItem:
    item_key: str
    kind: ProjectWorkItemKind
    generation: int
    dependencies: tuple[str, ...]
    agent_name: str
    agent_id: str
    agent_version: int
    agent_bundle_location: str
    declared_provider_family: str
    harness: str
    host_id: str
    workspace: str
    action_receipts: tuple[ProjectRunActionAdapterReceipt, ...]
    recovery_fence_receipt: ProjectRunRecoveryFenceReceipt
    terminal_authority_receipt: ProjectRunTerminalAuthorityReceipt
    prompt: str = field(repr=False)
    conversation_id: str
    turn_key: str
    recovery_fence_digest: str
    authority_profile_digest: str
    terminal_authority_digest: str

@dataclass(frozen=True, slots=True)
class CompiledProjectRun:
    schema_version: int
    workspace_id: int
    run_id: str
    project_id: str
    parent_conversation_id: str
    blueprint_id: str
    blueprint_version: int
    blueprint_digest: str
    compiled_digest: str
    items: tuple[CompiledProjectWorkItem, ...]

@dataclass(frozen=True, slots=True)
class ProjectRunCompileDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    compiled_run: CompiledProjectRun | None

hash_project_run_idempotency_key(key: str) -> str

compute_project_run_request_fingerprint(
    *,
    workspace_id: int,
    owner_scope_key: str,
    project_id: str,
    parent_conversation_id: str,
    blueprint: TeamBlueprint,
    work_items: tuple[ProjectWorkItemSpec, ...],
) -> str

compile_project_run(
    *,
    context: ProjectRunCompileContext,
    blueprint: TeamBlueprint,
    work_items: tuple[ProjectWorkItemSpec, ...],
    bindings: tuple[ProjectWorkItemBinding, ...],
    registry_snapshot: ProjectRunCapabilityRegistrySnapshot,
) -> ProjectRunCompileDecision
```

`ProjectRunCompileDecision.outcome` uses the existing `VALID`/`INVALID` constants. Runtime evaluation defines `RUNTIME_REACHABILITY_PASS = "pass"` and `RUNTIME_REACHABILITY_NON_PASS = "non_pass"`; `RuntimeReachabilityDecision.outcome` is exactly one of those persisted values.

Each item must carry exactly one action receipt for every canonical action class `("tool", "child_delegation", "mcp", "shell_filesystem", "terminal", "external_action")`, with no duplicate or extra class. Every receipt requires a non-empty server adapter id, positive adapter version, and 64-hex contract digest, and must match an exact entry in the trusted `ProjectRunCapabilityRegistrySnapshot`. The recovery-fence and terminal-authority receipts follow the same registry-membership rule; terminal `authority_kind` is exactly `relay_response` or `native_bound_runner`. Missing, unknown, self-declared, duplicated, or registry-mismatched descriptors fail closed. Compute the authority-profile, recovery-fence, and terminal-authority digests from the complete versioned descriptors inside the compiler, not in a caller. Canonical reason-code order is:

```python
(
    "MALFORMED_PROJECT_RUN_INPUT",
    "BLUEPRINT_INVALID",
    "ITEM_COUNT_INVALID",
    "ITEM_KEY_DUPLICATE",
    "ITEM_KIND_INVALID",
    "ITEM_AGENT_UNKNOWN",
    "ITEM_DEPENDENCY_UNKNOWN",
    "ITEM_SELF_DEPENDENCY",
    "ITEM_DEPENDENCY_CYCLE",
    "ITEM_TOPOLOGY_INVALID",
    "REVIEW_BINDING_INVALID",
    "ITEM_MUTATION_FORBIDDEN",
    "PROMPT_INVALID",
    "DECLARED_PROVIDER_UNRESOLVED",
    "PROVIDER_NOT_INDEPENDENT",
    "BINDING_MISSING",
    "BINDING_CONFLICT",
    "READ_ONLY_AUTHORITY_MISSING",
    "RECOVERY_FENCE_MISSING",
    "TERMINAL_AUTHORITY_MISSING",
)
```

Extend the existing `provider_family()` rules in `omnigent/entities/delivery_receipt.py` rather than creating a second vendor resolver. The pure project-run module imports that resolver.

- [ ] **Step 3: Pin canonical bytes and deterministic identity golden vectors.**

Tests must assert the exact canonical JSON byte literal for one fixture before hashing, then pin literal lowercase hash outputs for:

- request-body fingerprint;
- logical `blueprint_digest`;
- complete `compiled_digest`;
- producer/reviewer `conversation_id`;
- producer/reviewer `turn_key`;
- read-only authority, recovery fence, and terminal authority digests.

Prove that changing an Agent version, bundle, host, workspace, harness, or one valid registered adapter version/contract digest changes `compiled_digest` but not `request_body_fingerprint`; changing any client logical field changes the request fingerprint. Prove a missing action class, duplicate class, unknown adapter, non-positive adapter version, malformed digest, or receipt absent from the registry snapshot fails closed. Prove timestamps, Project.config, and idempotency key never enter either compiled payload.

Add literal negative `repr()` assertions: prompt text is absent from `repr(ProjectWorkItemSpec)`, `repr(CompiledProjectWorkItem)`, and nested `repr(CompiledProjectRun)`. Import `field` from `dataclasses`; do not rely on logging discipline to hide these values.

- [ ] **Step 4: Write Runtime Reachability RED tests.**

Add the complete evidence types and evaluator contract:

```python
@dataclass(frozen=True, slots=True)
class RuntimeReachabilityItemEvidence:
    item_key: str
    generation: int
    state: str
    conversation_id: str | None
    response_id: str | None
    recovery_fence_digest: str | None
    authority_profile_digest: str | None
    terminal_authority_digest: str | None
    terminal_kind: str | None
    terminal_provenance: str | None
    reported_model: str | None
    observed_provider_family: str | None
    result_json: str | None = field(repr=False)
    result_digest: str | None
    ambiguous_effect: bool

@dataclass(frozen=True, slots=True)
class RuntimeReachabilityEventEvidence:
    sequence: int
    item_key: str | None
    generation: int | None
    event_type: str
    response_id: str | None
    result_digest: str | None

@dataclass(frozen=True, slots=True)
class RuntimeReachabilityEvidence:
    compiled_run: CompiledProjectRun
    items: tuple[RuntimeReachabilityItemEvidence, ...]
    events: tuple[RuntimeReachabilityEventEvidence, ...]

@dataclass(frozen=True, slots=True)
class RuntimeReachabilityDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    receipt_digest: str

evaluate_runtime_reachability(
    evidence: RuntimeReachabilityEvidence,
) -> RuntimeReachabilityDecision
```

Pin one `PASS` vector and one focused test for every ordered NON_PASS code from Section 13: `ITEM_NOT_SUCCEEDED`, `CONVERSATION_BINDING_MISSING`, `RECOVERY_FENCE_MISSING`, `READ_ONLY_AUTHORITY_MISSING`, `TERMINAL_AUTHORITY_MISSING`, `DISPATCH_ACK_MISSING`, `RESPONSE_BINDING_MISSING`, `TERMINAL_EVENT_MISSING`, `TERMINAL_PROVENANCE_INVALID`, `RESULT_SNAPSHOT_MISSING`, `RESULT_DIGEST_MISMATCH`, `PROVIDER_UNRESOLVED`, `DECLARED_PROVIDER_MISMATCH`, `PROVIDER_NOT_INDEPENDENT`, `DEPENDENCY_ORDER_VIOLATION`, and `AMBIGUOUS_EFFECT`. Prove the evaluator ignores `project_runs.state`, rejects generic idle/live-status evidence, and returns reason codes in canonical order.

- [ ] **Step 5: Implement the pure evaluator and run focused GREEN gates.**

The evaluator must be total and side-effect-free. It re-hashes canonical `result_json`, enforces the allowed `(terminal_kind, terminal_provenance)` pairs (`completed` with `relay_response` or `native_runner_stop`; `failed`/`cancelled` with `relay_response` or `native_runner_stop_failure`), checks exact event order for each generation, rejects invalid UTF-8 or a result above 64 KiB, and hashes the complete decision into `receipt_digest`.

```powershell
uv run --group test pytest tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py -q
uv run --group lint ruff check omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py
uv run --group lint pyrefly check omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py
git diff --check
```

Expected: all focused tests pass, Ruff exits 0, Pyrefly reports 0 errors on the two changed product files, and `git diff --check` is clean.

- [ ] **Step 6: Commit the pure contract.**

```powershell
git add omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py
git commit -m "feat(orchestration): add project run compile contract"
```

## Task 2: Add Domain Entities and the Six-Table Migration

**Files:**

- Create: `omnigent/entities/project_run.py`
- Modify: `omnigent/entities/__init__.py`
- Modify: `omnigent/db/db_models.py`
- Create: `omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py`
- Create: `tests/db/test_migration_project_runs.py`
- Modify: `tests/db/test_db_models.py`

- [ ] **Step 1: Write entity and migration RED tests.**

The tests must require six tables, no foreign keys, workspace-first composite identities, the exact unique constraints from Section 7, no column containing `secret`, and a downgrade to `ze3f4a5b6c7d` followed by upgrade to the single head. Add construction/round-trip assertions for these enums and immutable dataclasses. Include literal values proving compiled `payload_json` and item `result_json` never appear in the dataclass or nested projection `repr()`:

```python
class ProjectRunState(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"

class ProjectRunItemState(StrEnum):
    BLOCKED = "blocked"
    READY = "ready"
    DISPATCH_INTENT = "dispatch_intent"
    SESSION_BOUND = "session_bound"
    DISPATCH_STARTED = "dispatch_started"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED_DEPENDENCY = "cancelled_dependency"
    AMBIGUOUS = "ambiguous"

class ProjectRunReachabilityOutcome(StrEnum):
    PASS = "pass"
    NON_PASS = "non_pass"
```

Run:

```powershell
uv run --group test pytest tests/db/test_migration_project_runs.py tests/db/test_db_models.py -q
```

Expected RED: missing entity symbols/tables/revision.

- [ ] **Step 2: Implement complete immutable domain records.**

Create frozen, slotted dataclasses matching every Section 7 field:

```python
@dataclass(frozen=True, slots=True)
class ProjectRunBlueprint:
    id: str
    project_id: str
    blueprint_id: str
    blueprint_version: int
    schema_version: int
    blueprint_digest: str
    compiled_digest: str
    payload_json: str = field(repr=False)
    created_at: int

@dataclass(frozen=True, slots=True)
class ProjectRun:
    id: str
    project_id: str
    user_id: str | None
    owner_scope_key: str
    parent_conversation_id: str
    blueprint_record_id: str
    state: ProjectRunState
    idempotency_key_hash: str
    request_body_fingerprint: str
    revision: int
    next_event_sequence: int
    reachability_outcome: ProjectRunReachabilityOutcome | None
    reachability_reason_codes: tuple[str, ...]
    reachability_receipt_digest: str | None
    created_at: int
    updated_at: int | None
    terminal_at: int | None

@dataclass(frozen=True, slots=True)
class ProjectRunItem:
    id: str
    run_id: str
    item_key: str
    kind: str
    generation: int
    dependencies: tuple[str, ...]
    agent_name: str
    agent_id: str
    agent_version: int
    agent_bundle_location: str
    declared_provider_family: str
    state: ProjectRunItemState
    conversation_id: str
    turn_key: str
    lease_owner: str | None
    lease_expires_at: int | None
    dispatch_started_at: int | None
    dispatch_ack_at: int | None
    dispatch_ack_source: str | None
    recovery_fence_state: str
    recovery_fence_digest: str
    authority_profile_digest: str
    terminal_authority_digest: str
    response_id: str | None
    terminal_provenance: str | None
    terminal_source_key: str | None
    reported_model: str | None
    observed_provider_family: str | None
    result_json: str | None = field(repr=False)
    result_digest: str | None
    safe_error_code: str | None
    safe_error: str | None = field(repr=False)
    revision: int
    created_at: int
    updated_at: int | None
    terminal_at: int | None

@dataclass(frozen=True, slots=True)
class ProjectRunEvent:
    id: str
    run_id: str
    sequence: int
    item_id: str | None
    generation: int | None
    event_type: str
    source_key: str | None
    payload_json: str = field(repr=False)
    occurred_at: int
    created_at: int

@dataclass(frozen=True, slots=True)
class ProjectRunProjection:
    blueprint: ProjectRunBlueprint
    run: ProjectRun
    items: tuple[ProjectRunItem, ...]

project_run_owner_scope_key(user_id: str | None) -> str
```

`project_run_owner_scope_key` returns exactly `f"user:{user_id}"` for a non-empty authenticated identity and `single-user` for `None`; an empty string is invalid. Also define full `ProjectRunTerminalObservation` and `ProjectRunEvidenceLink` records with the fields in Sections 7.5 and 7.6. Export all public records/enums/helper from `omnigent/entities/__init__.py`. Negative tests must prove raw blueprint payload, item result/safe-error text, and serialized event payload are absent from all direct and nested projection `repr()` output.

- [ ] **Step 3: Add the six ORM models and exact constraints.**

Add `SqlProjectRunBlueprint`, `SqlProjectRun`, `SqlProjectRunItem`, `SqlProjectRunEvent`, `SqlProjectRunTerminalObservation`, and `SqlProjectRunEvidenceLink` to `db_models.py`. Use `Uuid16` for 32-hex identities, `CompressedText` for canonical JSON/prompt/result payloads, `String(64)` for SHA-256, and `BigInteger` workspace keys. Add these exact uniqueness rules:

```text
SqlProjectRunBlueprint             -> project_run_blueprints
SqlProjectRun                      -> project_runs
SqlProjectRunItem                  -> project_run_items
SqlProjectRunEvent                 -> project_run_events
SqlProjectRunTerminalObservation   -> project_run_terminal_observations
SqlProjectRunEvidenceLink          -> project_run_evidence_links
```

```text
uq_project_run_blueprint_compiled:
  workspace_id, project_id, blueprint_id, blueprint_version, compiled_digest
uq_project_run_idempotency:
  workspace_id, project_id, owner_scope_key, idempotency_key_hash
uq_project_run_item_generation:
  workspace_id, run_id, item_key, generation
uq_project_run_item_conversation:
  workspace_id, conversation_id
uq_project_run_event_sequence:
  workspace_id, run_id, sequence
uq_project_run_event_source:
  workspace_id, run_id, source_key
uq_project_run_terminal_source:
  workspace_id, run_id, source_key
uq_project_run_terminal_item_generation:
  workspace_id, item_id, generation
uq_project_run_evidence_link:
  workspace_id, run_id, kind, reference_id
```

Every table has primary key `(workspace_id, id)`. Add these exact secondary indexes, all beginning with `workspace_id`:

```text
ix_project_run_blueprints_project:
  workspace_id, project_id, created_at, id
ix_project_runs_owner:
  workspace_id, project_id, user_id, created_at, id
ix_project_run_items_due:
  workspace_id, state, lease_expires_at, updated_at, id
ix_project_run_events_page:
  workspace_id, run_id, sequence, id
ix_project_run_terminal_pending:
  workspace_id, processed_at, observed_at, id
ix_project_run_evidence_list:
  workspace_id, run_id, created_at, id
```

Do not add cross-database foreign keys.

- [ ] **Step 4: Add the one-head Alembic revision and round-trip it.**

The migration header must contain:

```python
revision: str = "zf4a5b6c7d8e"
down_revision: str | None = "ze3f4a5b6c7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
```

Create in parent-to-child order and drop in exact reverse order. Then run:

```powershell
uv run alembic -c omnigent/db/alembic.ini heads
uv run --group test pytest tests/db/test_migration_project_runs.py tests/db/test_db_models.py -q
uv run --group lint ruff check omnigent/entities/project_run.py omnigent/entities/__init__.py omnigent/db/db_models.py omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py tests/db/test_migration_project_runs.py tests/db/test_db_models.py
uv run --group lint pyrefly check omnigent/entities/project_run.py omnigent/db/db_models.py
git diff --check
```

Expected: only `zf4a5b6c7d8e (head)`, migration/entity tests pass, Ruff/Pyrefly clean.

- [ ] **Step 5: Commit the schema slice.**

```powershell
git add omnigent/entities/project_run.py omnigent/entities/__init__.py omnigent/db/db_models.py omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py tests/db/test_migration_project_runs.py tests/db/test_db_models.py
git commit -m "feat(storage): add project run schema"
```

## Task 3: Persist Replay-Safe Run Creation and Owner-Scoped Projections

**Files:**

- Create: `omnigent/stores/project_run_store/__init__.py`
- Create: `omnigent/stores/project_run_store/sqlalchemy_store.py`
- Create: `tests/stores/test_project_run_store.py`

- [ ] **Step 1: Write creation, replay, and isolation RED tests.**

Tests must prove:

- creation commits one immutable blueprint, one run, producer `ready`, reviewer `blocked`, `RUN_CREATED` sequence 1, and producer `ITEM_READY` sequence 2 in one transaction;
- `next_event_sequence == 3` and all initial revisions are `0`;
- same scoped key plus same fingerprint returns the stored projection with `created is False`;
- same scoped key plus different fingerprint raises `ProjectRunIdempotencyConflict`;
- a losing concurrent insert re-reads the winner and applies the same comparison;
- workspace, user owner, project, and run mismatches return `None`/404-compatible results;
- a new store instance reads the identical projection after restart;
- blueprint payload is immutable, an exact same-run replay creates no second blueprint record, and different run ids receive distinct complete compiled snapshots;
- raw idempotency key, prompt text, result text, and credentials do not occur in event payloads or `repr()` output.

Run:

```powershell
uv run --group test pytest tests/stores/test_project_run_store.py -q
```

Expected RED: missing `ProjectRunStore` and SQL implementation.

- [ ] **Step 2: Define the narrow abstract store contract.**

Use these signatures:

```python
class ProjectRunIdempotencyConflict(RuntimeError):
    """A scoped idempotency key was reused for a different request body."""

class ProjectRunBindingConflict(RuntimeError):
    """Compiled workspace/owner binding conflicts with trusted store scope."""

class ProjectRunStateConflict(RuntimeError):
    """An expected project-run state or revision no longer matches."""

class ProjectRunStore(ABC):
    @abstractmethod
    def get_by_idempotency(
        self,
        *,
        project_id: str,
        user_id: str | None,
        idempotency_key_hash: str,
    ) -> ProjectRunProjection | None:
        """Return the owner-scoped replay candidate without resolving bindings."""

    @abstractmethod
    def create_or_replay(
        self,
        *,
        compiled_run: CompiledProjectRun,
        user_id: str | None,
        idempotency_key_hash: str,
        request_body_fingerprint: str,
        now: int,
    ) -> tuple[ProjectRunProjection, bool]:
        """Atomically insert a run or return the exact scoped replay winner."""

    @abstractmethod
    def get_projection(
        self,
        run_id: str,
        *,
        project_id: str,
        user_id: str | None,
    ) -> ProjectRunProjection | None:
        """Return one owner-scoped materialized run projection."""

    @abstractmethod
    def list_events(
        self,
        run_id: str,
        *,
        project_id: str,
        user_id: str | None,
        after_sequence: int,
        limit: int,
    ) -> tuple[list[ProjectRunEvent], bool]:
        """Return one bounded owner-scoped event page and its has-more flag."""
```

`get_by_idempotency` is the route/service pre-resolution seam. It must not read Agent, host, bundle, or Project.config state. Both store methods derive `owner_scope_key` with one shared pure helper (`f"user:{user_id}"` for an authenticated identity, otherwise `single-user`) instead of accepting an independently supplied owner key. Before insert, `create_or_replay` also requires `compiled_run.workspace_id == current_workspace_id()` and exact compiled project identity; mismatch raises `ProjectRunBindingConflict` before any row/event write.

- [ ] **Step 3: Implement one immediate transaction for create.**

Use the existing named managed-session pattern with an `immediate=True` writer. In one transaction:

1. find or insert the immutable compiled blueprint;
2. insert the run with `state=created`, `revision=0`, `next_event_sequence=3`;
3. insert deterministic producer/reviewer item ids derived from run/item/generation;
4. insert `RUN_CREATED` and `ITEM_READY` with deterministic event ids and bounded metadata-only payloads;
5. flush and build the stored projection.

Derive blueprint-record, item, and event ids as the first 32 lowercase hex characters of domain-separated SHA-256 using, respectively, `omnigent.project_run.blueprint_record.v1`, `omnigent.project_run.item.v1`, and `omnigent.project_run.event.v1`. Event payloads are canonical schema-v1 objects containing only ids, item keys, generation, state, and immutable digests; `occurred_at` and `created_at` are `now` but are not embedded in the payload.

Catch only the relevant `IntegrityError`; re-read the scoped winner, compare `request_body_fingerprint`, return exact replay or raise `ProjectRunIdempotencyConflict`. Never compare the winner with newly resolved bindings. Add negative tests under two `workspace_scope(...)` values proving a compiler result from tenant A cannot be inserted while tenant B is ambient, and proving the derived single-user/authenticated owner keys cannot be cross-read or overridden.

- [ ] **Step 4: Implement bounded projections and event pagination.**

Order items by producer then reviewer and events by sequence. Enforce `1 <= limit <= 100` inside the store even when called outside FastAPI. Fetch `limit + 1` to derive `has_more`. Every public owner-facing query includes `workspace_id`, `project_id`, and `user_id`; unscoped reconciliation reads are not part of this task.

- [ ] **Step 5: Run creation-store GREEN gates.**

```powershell
uv run --group test pytest tests/stores/test_project_run_store.py -q
uv run --group lint ruff check omnigent/stores/project_run_store tests/stores/test_project_run_store.py
uv run --group lint pyrefly check omnigent/stores/project_run_store
git diff --check
```

Expected: creation/replay/restart/isolation tests pass and static gates are clean.

- [ ] **Step 6: Commit replay-safe creation.**

```powershell
git add omnigent/stores/project_run_store/__init__.py omnigent/stores/project_run_store/sqlalchemy_store.py tests/stores/test_project_run_store.py
git commit -m "feat(storage): persist project run creation"
```

## Task 4: Add CAS Transitions, Leases, Terminal Inbox, and Atomic Finalization

**Files:**

- Modify: `omnigent/entities/project_run.py`
- Modify: `omnigent/stores/project_run_store/__init__.py`
- Modify: `omnigent/stores/project_run_store/sqlalchemy_store.py`
- Modify: `tests/stores/test_project_run_store.py`
- Modify: `omnigent/stores/project_store/sqlalchemy_store.py`
- Modify: `tests/stores/test_project_store.py`

- [ ] **Step 1: Write transition/event RED tests.**

Cover every named edge below and reject every skipped/backward edge, invalid field combination, stale revision, and stale/missing lease:

```text
DEPENDENCY_RELEASED              blocked -> ready
DISPATCH_INTENT_PERSISTED        ready -> dispatch_intent
SESSION_BOUND                    dispatch_intent -> session_bound
DISPATCH_STARTED                 session_bound -> dispatch_started
DISPATCH_ACKNOWLEDGED            dispatch_started -> running
RUNTIME_RESPONSE_ACKNOWLEDGED    dispatch_started -> running + response bound
TURN_RESPONSE_BOUND              running -> running
ITEM_SUCCEEDED                   running -> succeeded
ITEM_FAILED                      running -> failed
DEPENDENCY_CANCELLED             blocked -> cancelled_dependency
ITEM_AMBIGUOUS                   dispatch_intent | session_bound | dispatch_started | running -> ambiguous
```

Prove expected-revision conflicts, transition-plus-derived-event atomicity under injected flush failure, event source-key dedupe, strictly increasing per-run sequences under two writer-store instances, and no field/event write on a failed CAS. Explicitly prove that arbitrary event names, arbitrary payload keys, prompt/result/credential text in metadata, metadata above 4 KiB, and a mismatched edge/field set are structurally unrepresentable or rejected before SQL mutation.

- [ ] **Step 2: Add typed mutation commands and store methods.**

Use an edge discriminator and typed evidence fields; do not accept caller-provided `next_state`, `event_type`, or arbitrary payload mappings:

```python
class ProjectRunItemEdge(StrEnum):
    DEPENDENCY_RELEASED = "dependency_released"
    DISPATCH_INTENT_PERSISTED = "dispatch_intent_persisted"
    SESSION_BOUND = "session_bound"
    DISPATCH_STARTED = "dispatch_started"
    DISPATCH_ACKNOWLEDGED = "dispatch_acknowledged"
    RUNTIME_RESPONSE_ACKNOWLEDGED = "runtime_response_acknowledged"
    TURN_RESPONSE_BOUND = "turn_response_bound"
    ITEM_SUCCEEDED = "item_succeeded"
    ITEM_FAILED = "item_failed"
    DEPENDENCY_CANCELLED = "dependency_cancelled"
    ITEM_AMBIGUOUS = "item_ambiguous"

@dataclass(frozen=True, slots=True)
class ProjectRunItemTransition:
    edge: ProjectRunItemEdge
    item_id: str
    run_id: str
    expected_revision: int
    expected_state: ProjectRunItemState
    expected_lease_owner: str | None
    source_key: str | None
    occurred_at: int
    response_id: str | None = None
    dispatch_ack_source: str | None = None
    terminal_kind: str | None = None
    terminal_provenance: str | None = None
    reported_model: str | None = None
    observed_provider_family: str | None = None
    result_json: str | None = field(default=None, repr=False)
    result_digest: str | None = None
    safe_error_code: str | None = None
    safe_error: str | None = field(default=None, repr=False)

def acquire_item_lease(
    self,
    item_id: str,
    *,
    expected_revision: int,
    owner: str,
    now: int,
    ttl: int,
) -> ProjectRunItem | None

def transition_item(
    self,
    transition: ProjectRunItemTransition,
    *,
    now: int,
) -> ProjectRunItem
```

Maintain one private edge-contract table that derives expected/next state, exact canonical event sequence, allowed/required fields, lease behavior, and metadata keys. `DISPATCH_STARTED` derives `dispatch_started_at=now`; ACK edges derive `dispatch_ack_at=now`; terminal edges derive `terminal_at=now`. `dispatch_ack_source` is allowed only as `transport` for `DISPATCH_ACKNOWLEDGED` and is forced to `runtime_response` for `RUNTIME_RESPONSE_ACKNOWLEDGED`. The runtime-response edge appends `DISPATCH_ACKNOWLEDGED` then `TURN_RESPONSE_BOUND` with consecutive sequences in one transaction. `ITEM_SUCCEEDED` requires an already bound matching response, `terminal_kind=completed`, allowed successful provenance, reported model/provider, and a valid bounded result/digest; it appends `TURN_TERMINAL_OBSERVED` then `RESULT_SNAPSHOT_PERSISTED`. `ITEM_FAILED` requires failed/cancelled terminal evidence and never accepts a result snapshot.

Every non-null `source_key` is a server-derived lowercase 64-hex digest; the store rejects raw transport ids or arbitrary text there. Bound response/model/error-code fields have explicit length/character limits, event metadata serializes to at most 4 KiB UTF-8, and its private builder has no prompt, result text, safe-error text, credential, environment, or free-form extension key.

`acquire_item_lease` CAS-updates workspace/id/state/revision, sets owner/expiry, increments item revision, and returns that new revision; same-owner renewal and post-expiry steal use the same rule. For `DISPATCH_INTENT_PERSISTED`, `SESSION_BOUND`, `DISPATCH_STARTED`, and reconciler-authored `ITEM_AMBIGUOUS`, SQL additionally requires a non-empty `expected_lease_owner`, exact row owner, and `lease_expires_at > now`. Observer-authored response/terminal edges require a dedupe `source_key` instead of a reconciler lease. ACK/terminal/ambiguous/cancel edges clear the lease; intent/session/start retain it. A missing/expired/wrong-owner lease returns `ProjectRunStateConflict` with no mutation.

On the producer's first `DISPATCH_INTENT_PERSISTED`, the same transaction CAS-updates `project_runs` from `created/revision=0` to `running/revision=1`; the derived event payload includes `run_state="running"`, so the same event audits both materialized changes without inventing a new event outside the approved chain. Reviewer dispatch requires the run already be `running` and does not change run revision. Tests pin these exact run-state semantics and rollback both run/item writes together.

- [ ] **Step 3: Write lease and terminal-inbox RED tests.**

Prove one live owner, same-owner renewal, rejection before expiry, steal at exact expiry, positive TTL validation, and terminal rows that are idempotent by source key but conflict on a second response identity for the same item/generation. Prove generic `idle`, `live_status`, `external_session_status`, and partial-output inputs have no store method capable of creating an authoritative observation.

- [ ] **Step 4: Implement the authoritative terminal inbox contract.**

Add these methods:

```python
def record_terminal_observation(
    self,
    observation: ProjectRunTerminalObservation,
) -> tuple[ProjectRunTerminalObservation, bool]

def list_unprocessed_terminal_observations(
    self,
    *,
    limit: int = 32,
) -> list[ProjectRunTerminalObservation]

def mark_terminal_observation_processed(
    self,
    observation_id: str,
    *,
    expected_processed_at: int | None,
    processed_at: int,
) -> bool
```

Insertion is allowed only for `completed`, `failed`, or `cancelled` and provenance `relay_response`, `native_runner_stop`, or `native_runner_stop_failure`. The store validates non-empty exact run/item/conversation/turn/response identities and persists no raw transport frame. Terminal observation entities and transition commands mark safe error/result-bearing fields `repr=False`; add literal negative repr tests.

- [ ] **Step 5: Write and implement atomic finalization.**

Define a precondition, not a caller-selected outcome:

```python
@dataclass(frozen=True, slots=True)
class ProjectRunFinalizationPrecondition:
    expected_run_revision: int
    expected_item_revisions: tuple[tuple[str, int], ...]

def finalize_run(
    self,
    run_id: str,
    *,
    precondition: ProjectRunFinalizationPrecondition,
    now: int,
) -> ProjectRunProjection
```

Inside one immediate transaction, require run `running`, `expected_run_revision == 1`, and an exact unique `{producer, reviewer}` item-revision set, then load the persisted compiled blueprint, both generation-1 items, ordered events, and authoritative terminal observations and reject unless both items are terminal. Build `RuntimeReachabilityEvidence` from those locked rows and call `evaluate_runtime_reachability` there; no decision or terminal state crosses the public store boundary. Derive run state as `ambiguous` when either item is ambiguous, otherwise `failed` when either item failed/cancelled, otherwise `completed`. Persist the evaluator's outcome/reasons/receipt digest, derived run state/revision `2`/timestamps, `RUNTIME_REACHABILITY_EVALUATED`, and exactly one derived terminal run event using consecutive sequences.

Add negative tests proving a caller cannot force PASS/completed, non-terminal items cannot finalize, stale item/run revisions fail, failed/ambiguous items derive the matching run state, and a completed run may still persist `non_pass`. Inject a failure after evaluation and between the two event inserts; a restarted store sees either the entire locked-snapshot finalization or none of it.

- [ ] **Step 6: Preserve Project deletion semantics.**

Because repository rule R032 avoids foreign keys, update `SqlAlchemyProjectStore.delete()` to delete evidence links, terminal observations, events, items, runs, and blueprints for the owned project in reverse dependency order inside the same transaction before deleting `SqlProject`. Tests must prove:

- all six control-plane tables are empty after owned Project deletion;
- member conversations remain and retain the existing Project behavior;
- a foreign owner cannot trigger the cascade;
- no generic delete/update method is added to `ProjectRunStore`.

- [ ] **Step 7: Run transition-store GREEN gates.**

```powershell
uv run --group test pytest tests/stores/test_project_run_store.py tests/stores/test_project_store.py -q
uv run --group lint ruff check omnigent/entities/project_run.py omnigent/stores/project_run_store omnigent/stores/project_store/sqlalchemy_store.py tests/stores/test_project_run_store.py tests/stores/test_project_store.py
uv run --group lint pyrefly check omnigent/entities/project_run.py omnigent/stores/project_run_store omnigent/stores/project_store/sqlalchemy_store.py
git diff --check
```

Expected: CAS/lease/event/terminal/finalization/cascade tests pass and static gates are clean.

- [ ] **Step 8: Commit durable transitions.**

```powershell
git add omnigent/entities/project_run.py omnigent/stores/project_run_store/__init__.py omnigent/stores/project_run_store/sqlalchemy_store.py omnigent/stores/project_store/sqlalchemy_store.py tests/stores/test_project_run_store.py tests/stores/test_project_store.py
git commit -m "feat(storage): add project run transitions"
```

## Task 5: Add the Pre-Resolution Create Service

**Files:**

- Create: `omnigent/server/project_run_service.py`
- Create: `tests/server/test_project_run_service.py`

- [ ] **Step 1: Write idempotency-order RED tests with recording fakes.**

The fake binding compiler counts calls and can change Agent version, bundle, host, workspace, and capability inputs between calls. The fake wake port records run ids and can raise after commit. Tests must prove:

- existing same-fingerprint replay returns before the compiler is called;
- current binding drift does not change replay identity or stored projection;
- conflicting body returns 409-compatible `ProjectRunIdempotencyConflict` before compilation;
- an absent key compiles once, persists once, then wakes after commit;
- a unique-key race loser does not cause a second durable run;
- wake failure cannot roll back the committed run, and replay may signal wake again;
- workspace id is read from `current_workspace_id()` inside the service, authenticated/single-user owner scope is derived once by the shared helper, and a fake compiler returning another workspace is rejected by the store without rows/events;
- raw key and work-item prompts are absent from `repr(ProjectRunCreateCommand)` and every service log record;
- no launcher, runner, session, scheduled task, or model turn is invoked.

Run:

```powershell
uv run --group test pytest tests/server/test_project_run_service.py -q
```

Expected RED: missing service/protocol types.

- [ ] **Step 2: Implement the injected ports and service order.**

Use these contracts:

```python
class ProjectRunBindingCompiler(Protocol):
    def compile_new_run(
        self,
        *,
        context: ProjectRunCompileContext,
        blueprint: TeamBlueprint,
        work_items: tuple[ProjectWorkItemSpec, ...],
    ) -> ProjectRunCompileDecision:
        """Resolve immutable bindings and return one pure compile decision."""

class ProjectRunWakePort(Protocol):
    def wake(self, run_id: str) -> None:
        """Signal post-commit work availability without performing a model turn."""

@dataclass(frozen=True, slots=True)
class ProjectRunCreateCommand:
    project_id: str
    user_id: str | None
    parent_conversation_id: str
    idempotency_key: str = field(repr=False)
    blueprint: TeamBlueprint
    work_items: tuple[ProjectWorkItemSpec, ...]

@dataclass(frozen=True, slots=True)
class ProjectRunCreateResult:
    projection: ProjectRunProjection
    replayed: bool

class ProjectRunService:
    def __init__(
        self,
        *,
        store: ProjectRunStore,
        binding_compiler: ProjectRunBindingCompiler,
        wake_port: ProjectRunWakePort,
        clock: Callable[[], int],
        run_id_factory: Callable[[], str],
    ) -> None:
        """Bind deterministic testable dependencies without starting a runner."""

    def create(self, command: ProjectRunCreateCommand) -> ProjectRunCreateResult:
        """Create or replay one run using the fixed ordering below."""
```

The command accepts neither workspace nor owner-scope key. The exact order is:

1. read trusted `current_workspace_id()`, derive the owner key from `user_id`, hash the validated key, and compute the request fingerprint from those stable caller/project/parent/body facts;
2. `store.get_by_idempotency(...)`;
3. return replay or raise conflict without calling `compile_new_run`;
4. generate one run id and compile only when absent;
5. reject an invalid compile decision without persistence;
6. require the returned `CompiledProjectRun.workspace_id` and project/parent identities to match the trusted compile context, then call `store.create_or_replay(...)` so the store independently repeats the workspace/project check and settles a race;
7. call `wake()` only after the store method returns.

Log wake failure with run id and no prompt/binding payload, then return the durable result. Slice B's five-second backstop will own eventual wake recovery; Slice A does not add that loop.

- [ ] **Step 3: Run service GREEN gates and commit.**

```powershell
uv run --group test pytest tests/server/test_project_run_service.py -q
uv run --group lint ruff check omnigent/server/project_run_service.py tests/server/test_project_run_service.py
uv run --group lint pyrefly check omnigent/server/project_run_service.py
git diff --check
git add omnigent/server/project_run_service.py tests/server/test_project_run_service.py
git commit -m "feat(server): coordinate project run creation"
```

## Task 6: Add Owner-Scoped Create, Projection, and Event Routes

**Files:**

- Create: `omnigent/server/schemas_project_runs.py`
- Create: `omnigent/server/routes/project_runs.py`
- Modify: `omnigent/server/app.py`
- Create: `tests/server/routes/test_project_runs.py`

- [ ] **Step 1: Write route authorization and replay RED tests.**

Build a candidate app with SQL stores, header auth, a real existing Project/parent conversation, a recording fake `ProjectRunBindingCompiler`, and a recording fake `ProjectRunWakePort`. Cover:

- unauthenticated create/read/event requests return 401;
- foreign Project/run returns 404;
- parent session requires `LEVEL_EDIT`, exists, and has `conversation.project_id == project_id`;
- missing, empty, over-128-character, or malformed `Idempotency-Key` fails without persistence;
- unknown request fields and client-supplied run state/conversation id/model/host/fallback fields are rejected;
- valid POST returns 202 and `replayed=false`; same replay returns 202, identical run id, `replayed=true`, and zero additional compiler calls;
- different body under the same key returns 409 before compiler resolution;
- GET exposes dispatch/authority evidence but omits prompts, result text, `turn_key`, terminal source keys, and `agent_bundle_location`; events use a strict metadata allowlist, omit those raw fields, and paginate after the exclusive sequence;
- `limit` accepts 1–100 and rejects 0/101;
- fake wake happens after the projection is queryable from a fresh store instance.

Run:

```powershell
uv run --group test pytest tests/server/routes/test_project_runs.py -q
```

Expected RED: missing schemas/router/app injection.

- [ ] **Step 2: Define strict wire models.**

All models use `ConfigDict(extra="forbid")`. Define request models for roster seats, review bindings, and blueprint. The exact work-item prompt model is repr-safe as well as shape-bounded:

```python
class ProjectRunWorkItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_key: str = Field(min_length=1, max_length=64)
    kind: Literal["producer", "reviewer"]
    agent_name: str = Field(min_length=1, max_length=255)
    prompt: str = Field(min_length=1, max_length=32_768, repr=False)
    dependencies: list[str] = Field(max_length=1)

class CreateProjectRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parent_session_id: str = Field(min_length=1, max_length=128)
    blueprint: ProjectRunBlueprintRequest
    work_items: list[ProjectRunWorkItemRequest] = Field(min_length=2, max_length=2)

class ProjectRunItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    item_key: str
    kind: str
    generation: int
    dependencies: list[str]
    agent_name: str
    agent_id: str
    agent_version: int
    declared_provider_family: str
    state: str
    conversation_id: str
    dispatch_started_at: int | None
    dispatch_ack_at: int | None
    dispatch_ack_source: str | None
    recovery_fence_state: str
    recovery_fence_digest: str
    authority_profile_digest: str
    terminal_authority_digest: str
    response_id: str | None
    terminal_provenance: str | None
    reported_model: str | None
    observed_provider_family: str | None
    result_digest: str | None
    error_code: str | None
    error: str | None
    revision: int
    created_at: int
    updated_at: int | None
    terminal_at: int | None

class ProjectRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    object: Literal["project.run"]
    project_id: str
    parent_session_id: str
    state: str
    blueprint_digest: str
    compiled_digest: str
    revision: int
    reachability_outcome: str | None
    reachability_reason_codes: list[str]
    reachability_receipt_digest: str | None
    items: list[ProjectRunItemResponse]
    created_at: int
    updated_at: int | None
    terminal_at: int | None

class CreateProjectRunResponse(ProjectRunResponse):
    replayed: bool

class ProjectRunEventMetadataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    item_key: str | None = None
    previous_state: str | None = None
    state: str | None = None
    run_state: str | None = None
    conversation_id: str | None = None
    response_id: str | None = None
    dispatch_ack_source: str | None = None
    terminal_kind: str | None = None
    terminal_provenance: str | None = None
    result_digest: str | None = None
    error_code: str | None = None
    blueprint_digest: str | None = None
    compiled_digest: str | None = None
    reachability_outcome: str | None = None
    reason_codes: list[str] = Field(default_factory=list)
    receipt_digest: str | None = None

class ProjectRunEventResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    object: Literal["project.run.event"]
    sequence: int
    item_id: str | None
    generation: int | None
    event_type: str
    payload: ProjectRunEventMetadataResponse
    occurred_at: int
    created_at: int

class ProjectRunEventListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object: Literal["list"]
    data: list[ProjectRunEventResponse]
    has_more: bool
```

Define strict `ProjectRunErrorDetail`/`ProjectRunErrorResponse` models and use them for documented 400, 401, 403, 404, and 409 responses. No operation may expose an unconstrained object schema.

- [ ] **Step 3: Implement authorization before service/store access.**

The route factory signature is:

```python
def create_project_runs_router(
    *,
    service: ProjectRunService,
    store: ProjectRunStore,
    project_store: ProjectStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> APIRouter
```

For every handler: resolve `user_id`, fetch the owned Project, and return 404 for missing/foreign. For POST, require `LEVEL_EDIT` when permission storage is enabled, resolve the parent conversation, and reject a project mismatch before building `ProjectRunCreateCommand`. The route passes only the server-resolved `user_id`; `ProjectRunService` reads the ambient workspace and derives the owner key.

Run synchronous service/store calls through `asyncio.to_thread`; do not block the FastAPI event loop while a fake or future binding compiler reads Agent/host state. The serializers parse only the strict canonical event metadata allowlist above and never return prompt/result payloads, raw idempotency data, adapter descriptors, `turn_key`, `terminal_source_key`, or bundle locations.

Add these operations:

```text
POST /projects/{project_id}/runs                    202 create_project_run
GET  /projects/{project_id}/runs/{run_id}           200 get_project_run
GET  /projects/{project_id}/runs/{run_id}/events    200 list_project_run_events
```

`after_sequence` defaults to 0 and is exclusive; `limit` defaults to 100. No list-all, retry, cancel, replan, delete, PATCH, evidence-link, or internal terminal route exists in Slice A.

- [ ] **Step 4: Add optional app composition without production CLI wiring.**

Add optional `project_run_service: ProjectRunService | None = None` and `project_run_store: ProjectRunStore | None = None` parameters to `create_app()`, store them on `app.state`, and mount the router only when both are present alongside `project_store`. Do not modify `omnigent/cli.py`: the ordinary installed server must not expose an execution API that cannot yet reach a runner. Slice B will provide the real compiler/wake composition.

- [ ] **Step 5: Run route GREEN gates and commit.**

```powershell
uv run --group test pytest tests/server/routes/test_project_runs.py tests/server/test_project_run_service.py -q
uv run --group lint ruff check omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py tests/server/routes/test_project_runs.py
uv run --group lint pyrefly check omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py
git diff --check
git add omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py tests/server/routes/test_project_runs.py
git commit -m "feat(server): add project run routes"
```

## Task 7: Publish the Optional API Schema

**Files:**

- Modify: `scripts/dump_openapi.py`
- Modify: `openapi.json`
- Verify: `tests/server/test_openapi_drift.py`
- Modify: `tests/server/routes/test_project_runs.py`

- [ ] **Step 1: Write the OpenAPI RED assertions.**

In the route test, require stable operation ids, 202 for POST, concrete request/response models, `additionalProperties: false`, the required `Idempotency-Key` header, bounded event query parameters, and the absence of retry/cancel/delete/evidence/internal-terminal paths.

```powershell
uv run --group test pytest tests/server/routes/test_project_runs.py tests/server/test_openapi_drift.py -q
```

Expected RED: the generated spec lacks project-run wiring or `openapi.json` drifts.

- [ ] **Step 2: Wire only an OpenAPI-safe fake composition.**

Add a `project_runs` tag to `_TAGS`. In `_build_app_with_stub_stores()`, instantiate `SqlAlchemyProjectRunStore` and a `ProjectRunService` whose local compiler/wake stubs raise if invoked; OpenAPI generation never calls them. Pass both optional dependencies to `create_app()`. Do not add a fake launcher to production modules or `omnigent/cli.py`.

- [ ] **Step 3: Regenerate and verify the checked-in artifact.**

```powershell
uv run --group test python scripts/dump_openapi.py
uv run --group test python scripts/dump_openapi.py --check
uv run --group test pytest tests/server/routes/test_project_runs.py tests/server/test_openapi_drift.py -q
uv run --group lint ruff check scripts/dump_openapi.py tests/server/routes/test_project_runs.py
git diff --check
```

Expected: generator check exits 0, drift test passes, and only the three approved project-run paths appear.

- [ ] **Step 4: Commit the published schema.**

```powershell
git add scripts/dump_openapi.py openapi.json tests/server/routes/test_project_runs.py
git commit -m "docs(openapi): publish project run api"
```

## Task 8: Run Slice A Gates and Obtain Independent Review

**Files:**

- Verify all Slice A files in the exact codebase map
- Modify only bounded fixes returned by review, then re-run the affected task gate
- Update only the `FS-PROJECT-RUNTIME-SLICE-A-01` row in `D:\Raven CLI\LANES.md`

- [ ] **Step 1: Run the complete focused Slice A test set.**

```powershell
uv run --group test pytest tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py tests/db/test_migration_project_runs.py tests/db/test_db_models.py tests/stores/test_project_run_store.py tests/stores/test_project_store.py tests/server/test_project_run_service.py tests/server/routes/test_project_runs.py tests/server/test_openapi_drift.py -q
```

Expected: all selected tests pass. Record exact test count, duration, command, exit status, and candidate SHA.

- [ ] **Step 2: Run focused repository gates.**

```powershell
uv run --group lint ruff check omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py omnigent/entities/project_run.py omnigent/entities/__init__.py omnigent/db/db_models.py omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py omnigent/stores/project_run_store omnigent/stores/project_store/sqlalchemy_store.py omnigent/server/project_run_service.py omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py scripts/dump_openapi.py tests/orchestration/test_project_run.py tests/db/test_migration_project_runs.py tests/stores/test_project_run_store.py tests/server/test_project_run_service.py tests/server/routes/test_project_runs.py
uv run --group lint pyrefly check omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py omnigent/entities/project_run.py omnigent/db/db_models.py omnigent/stores/project_run_store omnigent/stores/project_store/sqlalchemy_store.py omnigent/server/project_run_service.py omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py
uv run alembic -c omnigent/db/alembic.ini heads
uv run --group test python scripts/dump_openapi.py --check
git diff --check
git status --short
```

Expected: Ruff 0, Pyrefly 0 changed-file errors, one Alembic head `zf4a5b6c7d8e`, OpenAPI check 0, clean diff check, and clean worktree after the task commits.

- [ ] **Step 3: Run explicit architecture-negative scans.**

```powershell
rg -n 'Temporal|LangGraph|new scheduler|background poller|ScheduledTask|scheduled/fire|internal/project-run-sessions|post_project_run_terminal_observation|launch_and_dispatch|_run_turn_bg' omnigent/orchestration/project_run.py omnigent/entities/project_run.py omnigent/stores/project_run_store omnigent/server/project_run_service.py omnigent/server/routes/project_runs.py
rg -n 'prompt|result_json|Idempotency-Key|idempotency_key' omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/stores/project_run_store/sqlalchemy_store.py
```

Expected: the first scan has no runtime/scheduler integration hits beyond explanatory docstrings that explicitly deny them. The second scan confirms raw prompt/result/idempotency data is confined to approved request/compiled storage paths and absent from event/API projection serializers.

- [ ] **Step 4: Commit any final mechanical gate correction.**

Only if a focused gate required a bounded correction:

```powershell
git add -- omnigent/orchestration/project_run.py omnigent/entities/delivery_receipt.py omnigent/entities/project_run.py omnigent/entities/__init__.py omnigent/db/db_models.py omnigent/db/migrations/versions/zf4a5b6c7d8e_add_project_run_tables.py omnigent/stores/project_run_store/__init__.py omnigent/stores/project_run_store/sqlalchemy_store.py omnigent/stores/project_store/sqlalchemy_store.py omnigent/server/project_run_service.py omnigent/server/schemas_project_runs.py omnigent/server/routes/project_runs.py omnigent/server/app.py scripts/dump_openapi.py openapi.json tests/orchestration/test_project_run.py tests/stores/test_delivery_receipt_store.py tests/db/test_migration_project_runs.py tests/db/test_db_models.py tests/stores/test_project_run_store.py tests/stores/test_project_store.py tests/server/test_project_run_service.py tests/server/routes/test_project_runs.py
git commit -m "test(orchestration): close project run slice a gates"
```

Before committing, compare `git diff --cached --name-only` byte-for-byte with the applicable subset of that allowlist; any other path blocks the commit. Verify `git show --stat --oneline HEAD` contains no unowned path before accepting it.

- [ ] **Step 5: Request independent exact-artifact review.**

Give a read-only reviewer from a different agent/model family:

- exact base SHA and candidate SHA;
- the output of `git diff --stat $reviewBase..$reviewCandidate` and `git diff $reviewBase..$reviewCandidate`, where `$reviewBase` is the lane's accepted base SHA and `$reviewCandidate = git rev-parse HEAD`;
- approved spec and this plan;
- focused test/Ruff/Pyrefly/Alembic/OpenAPI receipts;
- acceptance questions: spec coverage, idempotency-before-binding order, versioned registered adapter receipts, repr/log redaction, edge-derived events, live-lease guard, transaction-local persisted-evidence finalization, exact `created→running→terminal` revisions, owner/workspace isolation, strict GET/event evidence projection, migration head correctness, project cascade, optional-only app composition, and absence of Slice B/C behavior.

The reviewer returns `APPROVE` or `BLOCK` with file/line findings. A blocking finding becomes a bounded fix task owned by the implementer, reruns its focused RED/GREEN gate, creates a new commit, and receives a fresh read-only review. The author never self-credits acceptance.

- [ ] **Step 6: Run the public mirror on the accepted candidate.**

After independent `APPROVE`, publish only through the repository mirror workflow documented in `deploy/mirror-ci/README.md`:

```powershell
python deploy/mirror-ci/mirror_sync.py --mirror-url https://github.com/RavenFS2/familiar-studio-ci.git --source codex/fs-project-runtime-slice-a-01 --baseline 7b5f783fd713dadc1788e2c1aeb699ddc6330168
```

Poll the public Actions API no more frequently than every 150 seconds. Compare candidate and baseline jobs before attributing failures; the six known host-daemon failures are not Slice A regressions without a changed baseline result.

- [ ] **Step 7: Write the immutable handoff and stop.**

Update the one implementation lane with:

- exact candidate SHA and commit chain;
- changed-path list and scope proof;
- SHA-256, bytes, and LF-line counts for the spec, plan, and any handoff artifact;
- exact commands/exits/test counts;
- independent reviewer identity/family/verdict and finding count;
- mirror run/job URLs and baseline comparison;
- explicit statements that installed/runtime copies were untouched and `LIVE-RUN` was not attempted;
- remaining Slice B/C gates and ownership needs.

Do not merge, push the product branch, install, release, or begin Slice B under this plan.
