# Tasks: the durable unit of work

FS-TASK-ENTITY-01.

A conversation records what was said. It does not record what was asked
for, whether it was achieved, or why it stopped — in a live store every
item carries the same status value, so "did this work?" has no answer to
read. A **task** is that record: declared before the work starts,
carrying a checkable definition of done, and closed with a verdict and a
reason.

This is not the first task table in this codebase. Upstream shipped one
and dropped it in migration `b9c1d2e3f4a5`, stating the reason plainly:
nothing ever called `task_store.create()`. The difference here is not
the schema — it is that a task cannot exist without a definition of
done, cannot be closed without a reason, and cannot be closed as
succeeded without recorded evidence. If you are adding a code path that
completes work, it belongs on this API.

## Lifecycle

```
draft ──► ready ──► running ──► succeeded
  │         │         │  ▲          
  │         │         │  └── ready   (retry, if the attempt budget allows)
  │         │         └────► failed
  └─────────┴───────────────► abandoned
```

`succeeded`, `failed` and `abandoned` are **terminal**: they carry a
`terminal_reason`, and nothing transitions out of them. These are the
states a completion metric counts.

The rules live in one place —
`omnigent/orchestration/task_acceptance.py`, pure and side-effect free —
and are applied by `TaskStore.transition()` inside the transaction that
writes `state`. No caller writes `state` directly, including this
repository's own routes. A refusal returns reason codes and writes
nothing.

Every terminal transition of a parent task is refused while a direct child
remains open. Cancellation and reconciliation flows must close children before
closing their parent.

What the gate refuses:

| Reason code | What it means |
|---|---|
| `TRANSITION_ACCEPTANCE_INVALID` | Leaving `draft` without a well-formed acceptance criterion |
| `TRANSITION_ACCEPTANCE_NOT_PASSED` | Closing as succeeded with no passing check |
| `TRANSITION_ACCEPTANCE_STALE_ATTEMPT` | The passing check belongs to an earlier attempt |
| `TRANSITION_MANUAL_NEEDS_HUMAN` | A human-decided criterion closed by a machine-reported check |
| `TRANSITION_TERMINAL_REASON_MISSING` | Closing without saying why |
| `TRANSITION_TERMINAL_IMMUTABLE` | Reopening a closed task |
| `TRANSITION_ATTEMPTS_EXHAUSTED` | Starting an attempt the budget cannot pay for |
| `TRANSITION_NOT_ALLOWED` | An edge the machine does not have |

## Acceptance criteria

Every task declares one. Four kinds:

- **`command`** — `{"command": "pytest -q tests/foo", "expected_exit_code": 0}`
- **`artifact`** — `{"path": "out/clip.mp4", "sha256": "…", "min_size_bytes": 1024}`
- **`judge`** — `{"question": "…", "required_verdict": "APPROVE"}`
- **`manual`** — `{"instructions": "…"}`

`manual` is deliberately available and deliberately marked
`machine_checkable: false`. The previous platform closed 65 of 207
verifications as `not_automatable`; that third of the work was invisible
until someone counted it afterwards. Here it is a declared property of
the task, countable at any time — and a `manual` task can only be closed
as succeeded by a check whose provenance is `human_attested`.

A criterion may be re-declared while the task is in `draft` and never
after. Moving the goalposts mid-attempt is how work gets declared
complete without being complete.

## Acceptance checks

Evidence is append-only: `POST .../acceptance-checks` adds, and there is
no update and no delete. A failed check stays in the log next to the
passing one that eventually closed the work.

The store — not the caller — stamps each check's `attempt` (from the
task's own row), its `kind`, and its `seq` (per-task insertion order,
because the clock is seconds-granular). A caller therefore cannot claim
a check belongs to an attempt other than the one running.

Each check records a **provenance tier**:

| Tier | Meaning |
|---|---|
| `platform_observed` | The platform ran or read the thing itself |
| `human_attested` | A person stated the outcome under their identity |
| `agent_reported` | An agent said so — unverifiable at this layer |

The tier is recorded rather than enforced (except for `manual`
acceptance) because a fabricated tool result is indistinguishable from a
real one at this layer. Recording it keeps "closed on an observation"
and "closed on an assertion" countable apart instead of collapsing into
one success number.

## API

All routes are mounted when the server is built with a task store.

| Method | Path | What it does |
|---|---|---|
| `POST` | `/v1/tasks` | Declare a task (`start: true` also asks for `ready`) |
| `GET` | `/v1/tasks` | List, filtered by `conversation_id`, `parent_task_id`, `state` |
| `GET` | `/v1/tasks/{id}` | Fetch one |
| `PUT` | `/v1/tasks/{id}/acceptance` | Re-declare the criterion (draft only) |
| `PUT` | `/v1/tasks/{id}/conversation` | Rebind to the session now carrying the work |
| `POST` | `/v1/tasks/{id}/transitions` | Ask for one state change |
| `POST` | `/v1/tasks/{id}/acceptance-checks` | Record one evaluation |
| `GET` | `/v1/tasks/{id}/acceptance-checks` | Read the evidence log |

A refused transition is `400` with the reason codes in the message.

## Tools an agent calls

The REST API above is the human and script surface. An agent working
inside a turn uses four builtins, enabled per agent through
`tools.builtins` and dispatched by the runner to the same routes:

| Tool | What it does |
|---|---|
| `task_declare` | Declare the work and its acceptance criterion, and begin an attempt |
| `task_check` | Record what evaluating the criterion found, including failure |
| `task_close` | Close with a verdict and a reason |
| `task_list` | This session's tasks, or every task still open across sessions |

**An agent cannot vouch for itself.** `task_check` has no `provenance`
argument at all; the dispatch branch stamps `agent_reported`. So a
`manual` criterion — the one the server closes only on a
`human_attested` check — cannot be closed by an agent, and a
machine-checkable one closes with a permanent record that the evidence
was the agent's word. That is what keeps a completion number from
quietly becoming a self-assessment, and it is why the tier is worth
reading alongside any success rate.

Refusals reach the agent verbatim, with their reason codes. Being told
"you have not defined done" or "you have no passing check on this
attempt" is the mechanism working, not an error to route around.

After a restart or a handover, `task_list` with scope `open` is how an
agent finds work an ended session left behind — the session ending is
not the work ending.

## The number

```bash
python -m omnigent.task_metrics --database-uri "sqlite:///chat.db" --days 7
```

Read-only: it opens the store, runs one windowed query and writes
nothing, so pointing it at a live server's database is safe.
`--database-uri` is never defaulted — a metric tool that guesses at a
database can report confidently on the wrong one.

It prints two rates, and the second is the one to read:

- **completion** — succeeded over closed. Work still running is not
  counted as failed, so cutting a window mid-flight does not move it.
- **verified** — of those successes, how many rest on a check the
  platform observed or a person attested, rather than on the agent's own
  report.

A high completion rate with a low verified rate describes a system that
agrees with itself. Today the platform does not execute acceptance
criteria itself, so agent-closed work lands at `agent_reported` and the
verified rate is honestly near zero — that gap is the next piece of work,
and the metric names it instead of hiding it. `--fail-if-unverified`
turns that into a gate for claims that are supposed to mean something.

## A task is not owned by a session

`conversation_id` is a nullable reference, not part of the key. A task
survives a restart, a compaction, a model swap, and a quota wall,
because the thing being tracked is the work, not the transport — and it
can be rebound to whichever session picks the work up next. This is the
property that makes long-horizon work expressible at all.

## Worked example

```bash
# Declare and start
curl -sX POST localhost:16767/v1/tasks -H 'content-type: application/json' -d '{
  "goal": "Make tests/foo green",
  "acceptance": {"kind": "command", "spec": {"command": "pytest -q tests/foo"}},
  "max_attempts": 2,
  "start": true
}'

# Begin the attempt
curl -sX POST localhost:16767/v1/tasks/$ID/transitions -H 'content-type: application/json' \
  -d '{"target_state": "running"}'

# Record what the check actually found
curl -sX POST localhost:16767/v1/tasks/$ID/acceptance-checks -H 'content-type: application/json' \
  -d '{"outcome": "passed", "provenance": "platform_observed", "detail": {"exit_code": 0}}'

# Close it — refused with ACCEPTANCE_NOT_PASSED if the check above never happened
curl -sX POST localhost:16767/v1/tasks/$ID/transitions -H 'content-type: application/json' \
  -d '{"target_state": "succeeded", "terminal_reason": "acceptance command passed"}'
```
