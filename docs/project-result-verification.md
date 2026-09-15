# Verified project results and safe recovery

Verified: 2026-09-13. Delivery state and build ownership live in
`D:\Raven CLI\LANES.md` and `D:\Raven CLI\BUILD-LEDGER.md`.

## What closes a mission

The orchestrator supplies `receipts` to `mission_run` / `end_mission`: one
`{assertion_id, task_id, check_id}` per assertion. Each receipt must reference a
succeeded artifact task in the current conversation and its latest passing
`platform_observed` check on the current attempt. The runner loads those facts
from the server; values asserted in the tool arguments cannot establish trust.
While holding the mission update lock, it hashes the current workspace file and
requires the exact recorded SHA-256. Missing/changed/outside-workspace artifacts,
unavailable server evidence and agent-reported checks refuse closure.

Agents declare the final artifact criteria, run `task_check`, then `task_close`
before supplying the resulting IDs. Artifacts produced by workers must be
verified in the orchestrator's workspace/session before mission closure.
Evidence proves the declared criterion and file version at the observation
time. An existence-only criterion is not a functional test: use meaningful
checks and review to establish that the artifact satisfies the user's goal.
This does not turn workspace-local mission logs into a tamper-proof audit store.

## Recovery consumer

`task_recover(task_id)` is a framework-provided runner tool. After a session
resumes, the agent uses `task_list` and this tool for interrupted artifact work.
It reads `/v1/tasks/recovery?task_id=...`, checks the original conversation,
and only observes the saved artifact. The server atomically fences transitions
to the current runner, expected attempt, authoritative interruption and exact
new check. A local file lock serializes concurrent consumers.

Command criteria never run through this recovery consumer. Missing files,
ambiguous interruption, lost responses or exhausted budgets require attention;
they do not trigger another agent turn, shell command or delivery. A repeated
request on closed work returns its state without another check. A missing
artifact leaves the remaining attempt budget intact. Existing ordinary
`task_check` behavior remains available for intentional fresh work.

This consumer is invoked in a resumed conversation, not by a new background
service. It does not wake an offline host or reconstruct arbitrary process state.
`durable_run` timers separately require explicit `reconcile(now)`; `status` reads.

## User interface

Open **Результаты** in Jarvis navigation (`/results`). Select a task to see its
artifact path, last check, provenance, SHA-256 and stopping/recovery reason.
The conversation link opens the original task context. Ask Jarvis there to
check the interrupted task; the owner does not need to enter a tool command.

The overview counts tasks declared in the last seven days. The paginated list
contains all tasks. A success reported by an agent is visibly different from
a platform-observed result; an old attempt does not verify the current one.
The page only reads state. Refresh requests fresh data. Historical check hashes
are evidence of the observed version, not continuous filesystem monitoring.

## Repeatable local evaluation

With the project's test dependencies installed, run:

```console
python qa/project_readiness_eval.py --output /path/to/evaluation.json
```

The fixed suite runs artifact delivery, changed bytes, agent assertion,
interrupted artifact, interrupted command and stale-runner scenarios through
real server routes, isolated SQLite and runner dispatch. It records verified
task results, delivered results, attention requirements, actual manual
interventions, elapsed time and provider cost. Positive delivery and negative
safety cases have separate meaning: rejecting an unsafe case passes its
contract but does not count as a delivered result.

There are no model calls in this suite. Provider cost is zero for that explicit
reason; local compute and implementation cost are excluded. These numbers must
not be advertised as real-project completion rate, autonomous coding quality
or production cost. Those require an additional representative project cohort
on the deployed build with actual provider usage receipts.

For visual QA, serve `web` with Vite on `127.0.0.1:18793`, then run
`node qa/results_browser_check.cjs <screenshot-directory>` with Playwright
available (`FS_PLAYWRIGHT_MODULE` may locate an existing installation).
The preview uses static fixtures and blocks network access outside its own
Vite origin. It does not contact the installed desktop.
