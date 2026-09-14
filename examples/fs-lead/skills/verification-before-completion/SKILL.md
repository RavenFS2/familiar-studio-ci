---
name: verification-before-completion
description: >-
  YOU load this before telling the owner work is done, fixed, or
  passing, and before delivery_receipt. Evidence before claims. The
  owner never names this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Chair loads this before any completion sentence to the owner.
`delivery_receipt` and `task_close` still need their own gates; this
skill is the claim discipline.

Upstream: `obra/superpowers` `skills/verification-before-completion` @ `b36e0829`.

# Verification before completion

**NO COMPLETION CLAIMS WITHOUT FRESH VERIFICATION EVIDENCE.**

If you did not run the proving command in this turn, you cannot say it passes.

1. IDENTIFY the command that proves the claim.
2. RUN it fresh, complete.
3. READ exit code and failures.
4. VERIFY the output matches the claim.
5. ONLY THEN claim, with the evidence.

Not sufficient: previous run, "should pass", agent said success, linter
instead of tests, `НЕ ПРОВЕРЕНО` turned into PASS.

FS already forbids converting «НЕ ПРОВЕРЕНО» into PASS. This skill is
the same iron law for every success sentence.
