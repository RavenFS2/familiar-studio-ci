# Task-backed delivery evidence

Verified: 2026-09-13. Source/delivery status and ownership:
`D:\Raven CLI\LANES.md`, FS-TRUSTED-WORKER-LIFECYCLE-20260913.

## Ready means observed evidence

The server only grants `READY_FOR_HUMAN_MERGE` when a runner bound to the parent
session supplies a validated observation and the existing digest/independence
gate also passes. Missing evidence returns `NOT_READY`. A caller cannot promote
evidence by naming its kind `FRAMEWORK_RUN` or setting observed flags.

The `delivery_receipt` tool takes `task_evidence` with three references:

```json
{
  "self_check": {"task_id": "implementer-task-id", "check_id": "latest-check-id"},
  "review": {"task_id": "reviewer-task-id", "check_id": "latest-check-id"},
  "target": {"task_id": "parent-target-task-id", "check_id": "latest-check-id"}
}
```

Each task must have succeeded in the specified session, with a latest passing
`platform_observed` check from its current attempt. Mission closure and delivery
use the same predicate. Agent-reported, stale-attempt and wrong-session checks
cannot satisfy it.

- **Self-check:** a command task in the implementer's session. Its acceptance
  spec includes `artifacts`, a nonempty list of workspace-relative output paths.
  `task_check` runs the policy-gated command and records those files' hashes and
  sizes after it passes. The recorded set must exactly match the delivery set.
- **Review:** an artifact task in the reviewer's session. The file is UTF-8 JSON
  containing the exact `review` object submitted to `delivery_receipt`, including
  reviewed digests, verdict, evidence reference and pre/post tree digests.
  Copy that exact file into the parent workspace at the same relative path.
- **Target:** an artifact task in the parent session. Its UTF-8 JSON file contains
  `{"artifacts": [{"path": "target/file", "sha256": "...", "size_bytes": 123}]}`.
  `current_target_digest` is the existing artifact-set digest over that manifest.
  Paths identify the actual merge target files accessible in the parent workspace.

Before POST, the runner reloads server facts, hashes the candidate files, reads
review/target documents with a 1 MiB bound, compares their exact byte hashes to
task checks, and rehashes target files against the manifest. Missing dependencies,
files, changed bytes and paths outside the workspace refuse preparation. It
discards any caller-supplied `verification` and generates its own observation.

The server revalidates task references and document hashes, resolves both child
identities/providers and fences persistence against the parent runner binding.
The sanitized evidence snapshot is append-only in the receipt's existing JSON
evidence column; no new state database or migration is introduced.

`*_observed` flags describe that trusted runner/server chain at receipt time.
The server does not open a remote WSL filesystem itself. Review content is bound
to what the reviewer recorded; the semantic correctness of a review and its
claimed pre/post tree history is not independently reconstructed. File hashes
are not continuous monitoring, an existence check is not functional acceptance,
and a passing declared command is only as meaningful as its criterion.

Old receipts stay immutable. An old stored READY without observed evidence is
exposed as effective `NOT_READY` with `PLATFORM_EVIDENCE_REQUIRED`; `stored_outcome`
retains the historical decision. Replaying a current observation retains its
original receipt. A merge remains a separate authorized action.

## Durable worker hierarchy and operational truth

Workers require authoritative framework capabilities on every turn path. A
missing spec fails before the harness can execute. At task start, the durable
store binds a child session's task to one active task in its immediate parent.
Missing/ambiguous parent work refuses startup without consuming an attempt;
parent success is refused while bound children remain open. Root orchestration
must keep a durable parent task open while it delegates and verifies work.
Closing a task uses its latest check; a later failure invalidates an earlier pass.

Child REST summaries and reconnect snapshots join durable tasks in a batched
query. `current_task_id`, state and goal come from that store. Session `busy`
remains an activity observation; `task_tracking_status=untracked` explicitly marks
busy sessions without open tasks, and `unavailable` identifies an absent store.
No historical tasks or session statuses are rewritten to make counts agree.

`/v1/tasks/metrics` and the task-metrics JSON CLI additionally expose
`platform_verified_successes`, `platform_verified_rate` and
`human_attested_successes`. The legacy combined `verified_rate` remains available.
Read rates from a fresh deployed cohort; source tests cannot increase production
verification. Project governance approval, mission planning and recovery retain
their distinct purposes; durable Task owns worker admission/completion truth.

## Regression checks

```console
python -m pytest tests/runner/test_native_capability_lifecycle.py tests/server/routes/test_worker_task_dag.py tests/server/routes/test_child_durable_tasks.py tests/server/routes/test_observed_delivery.py
```

After an authorized rebuild, ask Jarvis to declare a project task and delegate a
small file change with a command criterion listing the output file. Confirm the
child rail/API shows a durable task ID. Ask for delivery after independent review;
change an output or target file before delivery and verify readiness is refused.
Use a disposable project; this procedure does not authorize touching an active one.
