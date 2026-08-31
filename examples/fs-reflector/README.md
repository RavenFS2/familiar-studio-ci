# fs-reflector — background session review (the learning loop)

The Hermes-style "background review" for this platform: periodically
re-reads recent conversations (via the `search_conversations` FTS
builtin), extracts durable facts, user corrections, and proven
workflows, then:

- updates the **target agent's** curated memory at its stable memory
  home `~/.omnigent/agent_memory/<target-name>/MEMORY.md` (hard-capped;
  see `omnigent/runtime/agent_memory.py` — the image's `memory/` files
  are only a first-run seed);
- proposes new skills as **drafts** under
  `<target-dir>/skills/_proposed/<name>/SKILL.md` — the write-approval
  gate: a draft only becomes active when a human moves it into
  `skills/<name>/`.

Set the target via `params.target_agent_name` (memory key) and
`params.target_agent_dir` (agent image directory for skill drafts).

## Run once

```bash
omnigent run examples/fs-reflector
```

## Schedule it

Use the platform's scheduled-tasks subsystem, e.g. nightly:

```
sys_scheduled_task_create(
  name="fs-reflector nightly",
  agent_id="<registered fs-reflector agent id>",
  prompt="Проведи разбор недавних сессий по своей инструкции.",
  rrule="FREQ=DAILY;BYHOUR=3;BYMINUTE=30",
)
```

or `POST /v1/scheduled-tasks` with the same fields.

## Semantics worth knowing

- Memory lives in the stable per-agent home and survives bundle
  updates; edits reach the target's system prompt at its **next**
  session (the snapshot is rendered at prompt-build time).
- The reflector's own `memory/MEMORY.md` seed tracks where the last
  review stopped, so runs don't re-cover the same ground.
