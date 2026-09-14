---
name: find-skills
description: >-
  YOU load this when the task might already have an FS skill or library
  card. Search local load_skill names and knowledge_library first. Never
  npx skills add. The owner never names this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Upstream: `vercel-labs/skills` `skills/find-skills` at
`80feb48868972d518436f26711509bc78595b5cb` (Apache-2.0). Their CLI searches
skills.sh and installs with `npx skills add`. **Do not do that here.**
Familiar Studio radar is request-only. You already have skills in this
bundle; look at `load_skill` descriptions and `knowledge_library`.

You invoke this. Talking to Jarvis is enough.

# Find skills (local)

Before inventing a workflow or asking the owner to install something:

1. Read the `load_skill` tool schema — every installed skill's `description`
   says when to use it. Call the matching `load_skill`.
2. If the task is domain knowledge (rate limit, chat, diagrams):
   `knowledge_library lookup`.
3. If a local skill matches, use it. Do not search the public web for a
   duplicate.
4. If nothing local matches, do the work with existing tools. Do **not**
   run `npx skills find` or `npx skills add` unless the owner explicitly
   asked to hunt GitHub.

## Local map (FS, not skills.sh)

| Need | Load |
|---|---|
| Owner-facing brevity | `i-have-adhd` |
| Route process skills | `using-superpowers` |
| Feature/bugfix code | `test-driven-development` |
| Unexpected fail | `systematic-debugging` |
| About to say done | `verification-before-completion` |
| UI / restyle | `frontend-design` / `fs-ui-redesign` |
| Schematic | `diagram-design` |
| Slice a coding DAG | `agentic-engineering` |
| Long mission | `zenith-mission` + `mission_run` |
| HOLD / cooldown | `durable-run` |
| Past friction | `team-learning` |
| Distributed design facts | `knowledge-library` group `system-design` |
