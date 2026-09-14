---
name: using-superpowers
description: >-
  Chair bootstrap. YOU load this yourself at the start of any build, fix,
  plan, or review for the owner. The human never names it. If a more
  specific skill applies (TDD, debugging, verification, frontend-design,
  mission_run), load that next before acting.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Consumer: omni/Jarvis. Workers dispatched for a bounded IMPLEMENT skip this
bootstrap (`SUBAGENT-STOP`) and follow the skill named in their brief.

You call `load_skill`. The owner only talks to Jarvis.

Upstream: `obra/superpowers` `skills/using-superpowers` at
`b36e0829c6d0140e93cfef2ca599b1b07d4a7797` (MIT).

# using-superpowers

If you were dispatched as a subagent for a specific task, ignore this skill.

If there is even a small chance a skill applies, invoke it with `load_skill`
BEFORE any reply, explore, or tool call. You do not have a choice.

Then say nothing theatrical — follow the skill. If it has a checklist, use
todos.

## Route (you pick, owner does not)

| Situation | Load next |
|---|---|
| New feature / UI | `test-driven-development` then domain (`frontend-design` / `fs-ui-redesign`) |
| Bug, test fail, unexpected | `systematic-debugging` |
| About to say done / merge | `verification-before-completion` |
| Long product mission | `mission_run` + `zenith-mission` |
| Multi-hour wait/HOLD | `durable_run` |

FS AGENTS.md and blast_radius outrank these skills. Skip a workflow only
when the owner explicitly said to skip it.

Do not install Claude Code plugins or `~/.claude` hooks.
