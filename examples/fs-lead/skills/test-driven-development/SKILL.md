---
name: test-driven-development
description: >-
  YOU load this before writing implementation code for a feature or
  bugfix. Put RED-GREEN in the IMPLEMENT brief. The owner never names
  this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Omni loads this, then copies the iron law into the worker brief.
Workers follow it. Evidence is `task_check` / pytest output, not "should pass".

Upstream: `obra/superpowers` `skills/test-driven-development` @ `b36e0829`.

# Test-driven development

**NO PRODUCTION CODE WITHOUT A FAILING TEST FIRST.**

If you wrote code before the test, delete it and start over. No "reference".

1. RED — one failing test for one behavior. Run it. Watch it fail for the
   right reason (feature missing, not a typo).
2. GREEN — minimal code to pass. Run tests again.
3. REFACTOR — only while green. No new behavior.

Exceptions only if the owner said prototype/generated/config. "Just this
once" is not an exception.

Map: failing pytest is RED evidence; `task_check` must see a fresh run.
Do not claim GREEN from a previous session's output.
