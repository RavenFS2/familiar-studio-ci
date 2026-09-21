# Productivity Evaluation Implementation Plan

**Goal:** Collect reproducible artifact checks and honest matched-run reports.
**Architecture:** Frozen experiment -> one-shot start/finish -> external checker
-> integrity-bound local receipt -> report including every planned slot.
**Tech stack:** Python 3.12 standard library; focused pytest; Ruff.
**Spec:** `docs/superpowers/specs/2026-09-15-productivity-evaluation-design.md`.
**Execution:** Sequential in this task using executing-plans; no subagents.

## Global constraints

- Only the new QA package, its tests/fixtures, these docs and own lane records.
- No model calls, canonical merge, public push, runtime writes or rebuild.
- Public functional checks are not blind/platform evidence or visual QA.
- Existing `qa/adaptive_delivery` and throughput ownership are read-only.

## 1. Frozen experiment and honest report

- [x] Add `tests/qa/test_productivity_experiment.py`: prepare all 3 cases with
  control/candidate repetitions; reject edited manifest, nonmatching bases,
  duplicate starts/finishes, invalid metrics and receipt modification. Report
  all slots, leave unreported cost unknown and suppress speedup for failed pairs.
- [x] Run `python -m pytest tests/qa/test_productivity_experiment.py -q` for RED.
- [x] Implement `qa/productivity/experiment.py`, `report.py`, `integrity.py`.
  Public functions: `prepare(root, repetitions, environment, budget_s)`,
  `begin(root, slot_id)`, `finish(root, slot_id, outcome, metrics=None)`,
  `report(root)`. All return JSON-serializable mappings. Slot IDs are validated
  against the frozen manifest; exclusive files prevent retry replacement.
- [x] Run focused GREEN and scoped Ruff; commit the tested slice with consumer.

## 2. Real scenario acceptance

- [x] Add `tests/qa/test_productivity_acceptance.py` and reference fixtures for
  HTTP persistence/validation, decimal rounding/regression and CSV idempotence/
  atomic validation. Prove broken candidates and deadlines produce failure.
- [x] Run the new tests for RED.
- [x] Implement `qa/productivity/cases.py`, `checks.py`, `processes.py` plus
  scenario briefs and initial money module. `evaluate(case_id, workspace,
  scratch, timeout_s)` returns deterministic check outcomes from real processes.
  Use explicit subprocess argv, isolated cwd, minimal environment and bounded
  lifetime. Hash candidate files before/after; prevent checking changed targets.
- [x] Run all focused tests and existing benchmark regressions; commit.

## 3. Operator CLI and handoff

- [x] Implement `qa/productivity/__main__.py` and README with complete
  prepare/begin/finish/report commands and evidence limitations.
- [x] Add CLI end-to-end regression and execute a locally authored good/broken
  fixture experiment. Never label this experiment a model performance run.
- [x] Review exact diff using code-review-and-quality; run focused tests,
  Ruff/format and diff checks. Retain source-only evidence and unresolved limits.
- [x] Commit clean branch; publish exact SHA in own lane and source-candidate
  record for the integration owner. Do not touch the competing lane's files.

## Execution result

Implemented sequentially without subagents. Baseline benchmark: 5 passed.
Collector RED: missing package; initial GREEN: 17 passed. Review regressions
for changed artifacts and clock rewind: 2 RED -> 2 GREEN. Final focused
composition: 37 passed, with two pre-existing pytest-timeout configuration
warnings. Ruff/format and project hot-file/orphan/test-quality gates passed.
Six real local reference/defective-program runs: 4 accepted functional checks,
2 acceptance failures, no overall speedup or policy promotion.

Source branch rebased without conflicts onto throughput canonical 72ca58d23.
The same 37 tests and six-run fixture series passed there. External lane/evidence
records carry the final source SHA. No model experiment, platform mutation,
canonical merge, build, restart or independent-agent review was performed.
