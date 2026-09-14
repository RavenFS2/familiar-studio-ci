# fs-reflector — fail-closed background session review

The Hermes-style "background review" for this platform: periodically
re-reads recent conversations (via the `search_conversations` FTS
builtin), extracts durable facts, user corrections, and proven
workflows, then reports:

- exact evidence-backed `ADD / REPLACE / REMOVE` proposals for the target
  agent's curated memory;
- complete proposed `SKILL.md` drafts for human review and application.

Set the target via `params.target_agent_name`.

The bundle is intentionally report-only. A fail-closed capability policy
allows only `search_conversations` and its own `memory_manage`; it denies the
framework's always-on filesystem, browser, scheduler, meta-dispatch, and
administrative tool surfaces.
The platform does not yet expose an authorized target-agent memory mutation
tool with `memory_manage`'s lock, atomic replace, cap, and injection checks.
Direct shell or generic file writes would bypass those guarantees, so the
reflector never claims that its proposals were applied. Its own
`memory_manage` may persist only a scan cursor in fs-reflector's own memory.

## Run once

```bash
omnigent run examples/fs-reflector
```

## Schedule it

Use the platform's scheduled-tasks subsystem from an authorized administrative
agent session (the reflector itself is denied scheduler tools), e.g. nightly:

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

- A human or future target-scoped builtin must apply accepted proposals;
  until then the target agent is unchanged.
- The reflector's own `memory/MEMORY.md` seed tracks where the last
  review stopped, so runs don't re-cover the same ground.
