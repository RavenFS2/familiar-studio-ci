---
name: systematic-debugging
description: >-
  YOU load this when you see a bug, test failure, or unexpected
  behavior, before proposing a fix. The owner never names this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Chair loads this instead of guessing a patch. After three failed fixes,
raise `mission_run` attention rather than a fourth guess.

Upstream: `obra/superpowers` `skills/systematic-debugging` @ `b36e0829`.

# Systematic debugging

**NO FIXES WITHOUT ROOT CAUSE INVESTIGATION FIRST.**

Phase 1 — evidence: read the error, reproduce, check recent diff, instrument
boundaries. Do not propose a fix yet.

Phase 2 — pattern: find working similar code, list differences.

Phase 3 — one hypothesis, smallest test of it. If wrong, new hypothesis.
Do not stack fixes.

Phase 4 — failing test (TDD) then one fix. Verify with
`verification-before-completion`. If three fixes failed, stop and question
architecture; tell the owner.

"Quick fix now, investigate later" means return to phase 1.
