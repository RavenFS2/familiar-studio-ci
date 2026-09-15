# Project productivity experiments

This CLI supplies real artifact checks and repeatable run collection alongside
the runtime scheduler. It never launches agents, mutates platform state or
promotes a policy. The operator starts projects through Familiar Studio's normal
admitted project path. This package can be used from a source checkout without
installing or rebuilding the desktop.

## Quick start (PowerShell, from the source checkout)

```powershell
python -m qa.productivity prepare D:/fs-evaluations/series-01 --repetitions 3 --environment "Record exact host, Python, models, efforts, tools, quota constraints and source/package revisions here" --budget-seconds 1800
python -m qa.productivity begin D:/fs-evaluations/series-01 money-r1-control
```

Use the prepared `workspaces/money-r1-control/TASK.md` as the project request.
The control has one writer with the same review/QA requirements as the candidate;
the candidate uses the policy being evaluated. Pin the same available models,
tools, environment and total resource limits; record actual route/Task/check
identities in a separate platform evidence bundle. The environment string is
an operator declaration, not a live probe or enforcement of model/quota limits.

Start the clock before any project development. Modify only the assigned
candidate directory. Once the normal project workflow has completed its own
implementation/review/repair cycle, evaluate its final candidate:

```powershell
python -m qa.productivity finish D:/fs-evaluations/series-01 money-r1-control --outcome completed --tokens 12345 --human-seconds 0
python -m qa.productivity report D:/fs-evaluations/series-01
```

Repeat in manifest slot order, which counterbalances control/candidate order
between repetitions. Prepared bases are byte-identical for each case, workspaces
are disjoint, and all slots exist before the first run. No retries replace an
original observation. Internal development repairs belong inside that original
run's budget. If an arm fails, use `--outcome failed|cancelled|timeout`; these
outcomes record exposure without running a candidate. Never enter 0 for unknown
token usage, cost or human time: omit the corresponding option.

The receipt has a locally observed artifact verdict, exact code/corpus hashes,
clock duration including final acceptance, and separately **operator-reported**
resource metrics. `accepted` means the public functional checks passed; it is
not full product, visual, deployment or platform acceptance. Cash cost is not
inferred from subscription token usage. Wall time includes operator waits and
machine contention: do not compare runs from different conditions.

## Three diagnostic project classes

| Case | Starting point | Checks |
|---|---|---|
| `money` | Existing module with a real float-rounding bug | Exact decimals, discounts, rounding, empty input, rejection |
| `import` | New CSV integration | Unicode, quoted fields, idempotence, upsert, atomic validation |
| `web` | New HTTP task board | HTML response, CRUD subset, validation, unique IDs, restart persistence |

No external dependency, account or service is needed for these functional
checks. Browser interaction, accessibility, visual quality, broad architecture,
security, scalability and deployment need additional evaluation. The fixture
web server under `tests/qa/productivity_fixtures` deliberately demonstrates only
HTTP acceptance and is not a passing example of a complete UI.

## Evidence boundaries and interruption

- Checkers and scenario briefs are public. `blind_evaluation` is always false.
  Do not export these records into the existing adaptive benchmark by inventing
  blind-evaluation, rubric or `platform_observed` flags.
- A manifest and each record have hashes to detect accidental edits; they are
  not signed evidence. An actor able to rewrite the collector can fabricate
  them. Keep the collector checkout and evidence outside the writer's admitted
  scope. Existing OS/admission isolation is still required for hostile code.
- `finish --outcome completed` executes candidate Python on the local machine.
  Use authorized disposable candidates. The minimal child environment does not
  inherit provider keys or user configuration, but this is not an OS sandbox.
- A finish intent is persisted before code execution. If interrupted, the slot
  remains `unresolved`; a second finish refuses to replay it. Inspect retained
  logs/artifacts and the original process before deciding on a separate new
  experiment. No automatic cleanup/retry/reconciliation of uncertain work occurs.
- Changing the collector/corpus requires a new experiment. Retain the original
  source revision to read an old series. Do not edit an experiment to make an
  existing receipt pass. Candidate changes during checking invalidate acceptance.
- Reports include every planned slot. Missing/running/unresolved runs stay in
  the denominator. Overall speedup is unavailable unless every pair passed;
  any displayed ratio is descriptive, not a causal gain or policy authorization.
  A small, public corpus cannot establish world leadership.

Exit codes: 0 successful command/check, 1 recorded nonaccepted finish,
2 invalid command, mismatched evidence or duplicate lifecycle operation.
Review the full report's outcome counts; `report` returning 0 only means the
report was read successfully. A never-finished run is reported as running and
cannot pass; the collector does not monitor or terminate external model work.

## Verification

```powershell
python -m pytest tests/qa/test_productivity_experiment.py tests/qa/test_productivity_acceptance.py tests/qa/test_productivity_cli.py tests/orchestration/test_delivery_benchmark.py -q
```

These tests execute locally authored reference and broken programs. They prove
the collector/checkers, not Familiar Studio's development productivity. Real
model comparisons remain a separate post-integration experiment.
