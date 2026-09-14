---
name: agentic-engineering
description: >-
  YOU load this before slicing an engineering DAG that agents will
  carry out. 15-minute units, eval-first, cost-aware FS roster
  routing. Never npx ecc-universal. The owner never names this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Upstream: `affaan-m/ECC` `skills/agentic-engineering` at
`c9148d0bb239ed01a95724a5928b98cdf9c30658` (MIT). Kitchen-sink harness
(68 agents / 291 skills / AgentShield / `npx ecc-universal`). **Do not
install that here.** Take the operating loop only.

You invoke this. Talking to Jarvis is enough. The owner never names
this skill.

Compose, do not replace: `test-driven-development` for code,
`verification-before-completion` before "done", `mission_run` for a
long product mission, `durable_run` for HOLD/cooldown. This skill is
how you slice and route, not a second mission kernel.

Never: `npx ecc-universal`, `/plugin install ecc@ecc`, AgentShield,
ECC memory vault, 291-skill copy, Kanban board (use `mission_run`).

# Agentic engineering

Agents implement and verify quality. Jarvis owns serious human escalations.
Routine plans and specifications are reviewed inside the team without human approval.
Chair plans, dispatches,
and verifies — it does not write the code.

## Eval-first (before the first worker)

1. Write the capability eval (what must now be true) and the regression
   eval (what must stay true). Put both in the worker brief /
   `task_declare` acceptance.
2. Run or cite the current baseline; capture the failure signature.
3. Dispatch implementation.
4. Re-run the same evals. Deltas, not vibes.

If you cannot name the eval, the unit is too big.

## 15-minute units

Each DAG node / worker dispatch:

- independently verifiable (one command or one artifact check)
- one dominant risk
- one done condition the reviewer can fail closed

If a slice needs two risks or cannot be checked in ~15 minutes of
agent work, split it.

## Cost-aware routing (FS roster, not Haiku/Sonnet/Opus)

Upstream maps Haiku / Sonnet / Opus. Here, pick the **already listed**
omni worker. Do not invent model names.

| Kind of work | Route |
|---|---|
| Classify, boilerplate, narrow transform, bulk EXPLORE | cheap: `pi`, `qwen_flash`, `kiro`, `opencode`, `nara_agnes` |
| Scoped implement / refactor / debug | mid: `muse` (use often), `glm`, `grok`, `qwen`, `hy3`, `deepseek` |
| Architecture, root-cause, multi-file invariants, chair judgment | frontier: `claude_code`, `codex`, `goose`, `agy`; chair stays Opus |

Escalate a tier only when the cheaper worker fails with a **reasoning
gap**, not a missing file. Independent REVIEW is still a different
model family than the author.

Track per dispatch: worker, retries, wall-clock, pass/fail. Do not
send frontier seats at "read the tree and summarize".

## Session

- Same child for tightly coupled units.
- New child after a phase change (plan → implement → review).
- Do not compact / drop context mid-debug.

## Review of agent-written code

Spend review on invariants, edges, error boundaries, auth, hidden
coupling, rollout. Skip style fights when format/lint already ran.
