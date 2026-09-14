---
name: durable-run
description: >-
  Use durable_run for multi-hour projects: Temporal primitives (activities,
  retries, heartbeats, timers, signals, child runs, saga) without a Temporal
  cluster. Load when a project must survive cooldown, HOLD, or a dead child.
---

# Durable run (Temporal as an idea)

There is no Temporal server. Builtin `durable_run` appends
`.omnigent/durable-runs/<run_id>.jsonl`. Always pass `now` (unix seconds)
on resume so due timers/retries/heartbeats fire.

If the tool is missing from the schema, report `DURABLE_RUN_UNAVAILABLE`.

## Protocol

1. `start` with `run_id`, `goal`, optional `version`/`queue`/`priority`.
2. `schedule_activity` kind `llm|git|review|shell|other`. Optional
   `max_attempts`, `backoff_seconds`, `heartbeat_timeout_seconds`, `now`.
   One open activity at a time.
3. Long LLM: `heartbeat` with `at=now` inside the timeout.
4. Finish: `complete_activity` (optional `compensate_kind` for saga) or
   `fail_activity`. Remaining attempts → `awaiting_retry` until reconcile.
5. Wait without a living session: `set_timer` **with `wake_at`**, or
   `await_signal` (e.g. `owner_push`). On wake: `reconcile now=` or
   `signal` with optional `payload`.
6. Sub-project: `spawn_child` then later `child_completed` / `child_failed`.
7. History too long: `continue_as_new` `new_run_id`.
8. After unrecoverable fail with compensations: `compensate` until `failed`.
9. `list` / `query` are read-only.
10. Cancel an in-flight wait/activity: `cancel` (saga if compensations exist).
11. `idempotency_key` on `schedule_activity` — a second complete with the same key is `duplicate_idempotency`.
12. After restart: `reconcile now=<unix>` with no `run_id` drains every run in the workspace.

Never put a model call in the workflow body. After the orchestrator
restarts, first call `reconcile` or `status` with `now`.
