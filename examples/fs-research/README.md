# fs-research — daily GitHub AI-trends radar

Scans GitHub for new fast-rising AI repositories (`github_trending`
builtin), scores each against the platform's needs, writes a dated
report with `INTEGRATE_CANDIDATE / WATCH / SKIP` verdicts, and keeps a
seen-log so nothing is evaluated twice. Verdicts are recommendations —
a human (or an explicitly authorized orchestrator) decides on
integration from the report.

## Run once

```bash
omnigent run examples/fs-research
```

Reports land in `reports/YYYY-MM-DD.md` under the session cwd; the
dedupe journal is `reports/seen.json`. Lessons that should influence
future scans accumulate in the agent's stable memory home
`~/.omnigent/agent_memory/fs-research/MEMORY.md` — the bundled
`memory/MEMORY.md` only seeds it on first run (see
`omnigent/runtime/agent_memory.py`).

`GH_TOKEN` / `GITHUB_TOKEN` are optional — anonymous GitHub search is
enough for a daily scan, a token just raises the rate limit.

## Schedule it daily

The platform's scheduled-tasks subsystem ("Automations") does the
recurrence — no new infrastructure. Register the agent, then create a
task with a daily RRULE, either from any agent session via the
always-on builtin:

```
sys_scheduled_task_create(
  name="fs-research daily",
  agent_id="<registered fs-research agent id>",
  prompt="Проведи ежедневный скан по своей инструкции.",
  rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
)
```

or via REST: `POST /v1/scheduled-tasks` with the same fields. Notes
from the scheduler's contract: RRULEs must fire no more often than
once per hour, missed fires are skipped (not replayed), overlapping
fires are skipped.
