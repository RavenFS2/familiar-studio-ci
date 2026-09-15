# Temporal as an idea — durable_run

**Status:** Implemented in source (this lane). Not a Temporal cluster.
**Date:** 2026-09-10
**Lane:** FS-DURABLE-RUN-20260910
**Amends:** 2026-09-01-durable-project-runtime-reachability-design.md §2
(still no Temporal/LangGraph runtime).

## Decision

Familiar Studio copies Temporal's *useful primitives* and does **not**
install the Temporal Service, SDK workers, or Temporal Cloud.

| Temporal | Familiar Studio |
|---|---|
| Workflow | `durable_run` history + reducer |
| Activity | `schedule_activity` kind `llm`/`git`/`review`/`shell`/`other` |
| Retry + backoff | `max_attempts`, `backoff_seconds`; phase `awaiting_retry` |
| Heartbeat | `heartbeat` + `heartbeat_timeout_seconds`; reconcile fails on miss |
| Sleep | `set_timer` with required `wake_at`; `reconcile(now)` fires it |
| Signal + payload | `await_signal` / `signal` `{payload}` |
| Query | `status` / `query` (read-only snapshot) |
| Child workflow | `spawn_child` / `child_completed` / `child_failed` |
| Continue-As-New | `continue_as_new` writes a new JSONL with `continued_from` |
| Saga | `compensate_kind` on complete; `compensate` LIFO after fail |
| Version | `version` on start |
| Task queue / priority | `queue`, `priority`; `list` sorts high priority first |
| Event history | `.omnigent/durable-runs/<run_id>.jsonl` |
| Worker processes | existing council + harnesses |

Clock is caller `now` (unix seconds). Replay never calls wall clock.
After process death: `durable_run action=reconcile now=<unix>`.

## Consumer

Orchestrators (`spawn: true`) receive builtin `durable_run` from
`compile_capability_plan`. Native relay dispatches it like
`artifact_manifest`.

## Still not Temporal Cloud

No Cassandra, no Temporal Web UI, no SDK worker fleet, no fairness
across hosts. Those stay out of the desktop. This lane closes the
*semantic* area: a project can wait, retry, compensate, and resume
from JSONL without an idle Opus session.
