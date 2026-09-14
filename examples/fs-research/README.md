# fs-research — request-only GitHub AI-trends radar

Verified: 2026-09-08. Run only when the user explicitly requests research.
Do not create schedules or background scans for this agent.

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

Reports land in `~/.omnigent/research/YYYY-MM-DD.md` and the dedupe
journal is `~/.omnigent/research/seen.json` (`OMNIGENT_RESEARCH_HOME`
overrides the directory; `omnigent.research.github_trending.journal_home`
is the code-side view of the same location). New journal entries retain both
`first_seen` and `stars_at_review`, while legacy date-string entries are read
backward-compatibly and migrated when next written. The bundle declares a
`write_paths` grant for that home because the file tools are otherwise
confined to cwd, and the write-confinement policy below pins every write to
the same prefix, so the session's git working tree stays clean.

A journal inside the checkout was restored by every branch switch, reset
and fresh worktree, so the radar silently re-proposed repositories it had
already scored. It is no longer tracked here. The entries from the first
live runs stay recoverable from git history — migrate them once, on the
machine that runs the radar (merge, do not overwrite, if a journal exists):

```bash
git show 06b53498:examples/fs-research/reports/seen.json > /tmp/seen-legacy.json
python -c "import json; from omnigent.research.github_trending import record_seen; print(record_seen(json.load(open('/tmp/seen-legacy.json'))))"
```

`record_seen` merges: keys already in the journal keep their first-seen date
and the file is created (with its directory) when there is none yet. A plain
shell redirect would overwrite whatever the radar has recorded since.

Skipping that step is safe but costs one duplicate scan: those
repositories get re-evaluated once and then recorded in the new journal.

Lessons that should influence
future scans accumulate in the agent's stable memory home
`~/.omnigent/agent_memory/fs-research/MEMORY.md` — the bundled
`memory/MEMORY.md` only seeds it on first run (see
`omnigent/runtime/agent_memory.py`).

The agent's policies deny file writes outside `~/.omnigent/research/`
and allow only the radar, its own memory, and bounded file read/write tools.
Shell, browser, scheduler, meta-dispatch, and administrative tools are denied
because the agent consumes untrusted internet text.

`GH_TOKEN` / `GITHUB_TOKEN` are technically optional, but anonymous
GitHub search shares one per-IP quota with everything else on the
machine and can 403 on the very first request. Authentication for a requested
scan uses the host's existing secret configuration.

## Seed the journal with work already done

`seen-seed.json` in this bundle carries the repositories a human-run radar
already evaluated, each with its verdict (`TAKEN` / `WATCH` / `SKIP`) and a
one-line reason. Installing it once stops the daily run from re-scoring work
that is already decided:

```bash
mkdir -p ~/.omnigent/research
cp examples/fs-research/seen-seed.json ~/.omnigent/research/seen.json
```

Copy it onto an EMPTY journal only — it is a starting point, not a merge. A
seeded repository still resurfaces on its own once its stars double, and the
verdict and note survive later runs, because the journal merges entries
rather than replacing them.

## Request-only operation

Use the one-shot command above after a user request. There is no automatic
integration or periodic research obligation. Reports remain recommendations;
implementing a candidate separately requires a real consumer and execution proof.
