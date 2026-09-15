# Adaptive delivery evaluation

The evaluator compares externally collected matched runs. It does not launch
agents, change a project, or promote a scheduling default:

```
python -m qa.adaptive_delivery.benchmark runs.json --output comparison.json
```

Input is `{"pairs": [{"control": {...}, "adaptive": {...}}], "scalar_margin": 0}`.
Each run contains a unique `id`, `policy` (`single_writer_control` or `adaptive`),
`workspace`, `contract_digest`, `starting_revision`, `environment`,
`resource_limits`, `acceptance_harness`, `terminal`, `blind_evaluation`,
`quality_floor_pass`, `accepted`, `quality_score` (0..1), `wall_time_s`,
`writer_execution_s`, and `evidence_scope`. Optional resource observations are
`tokens`, `cost_usd`, `user_corrections`, and `user_wait_s`; missing means unknown.
The same calibrated `quality_rubric` and contract-authorized
`scalar_margin_authorized` must accompany both arms for promotion eligibility.

Collect a pair using two disposable repositories from the same exact base and
the same Outcome Contract, tools, environment, budget and independent acceptance
harness. The control uses one writer; independent review/QA remains mandatory.
Use the normal project API and existing admission, not direct database writes.
Retain the source/package/live SHA, parent and child Task identities, complete
queue history, latest acceptance checks, exact candidate and canonical digests,
route/model observation provenance and artifacts for independent inspection.
Start the clock at contract freeze; stop only at integrated product acceptance.
Preserve failed runs and user interventions. Never replace a failed arm with a
successful retry or label a synthetic fixture as a live observation.

Ten complete pairs are required by this implementation before its fixed-seed
5000-resample paired bootstrap reports 95% intervals. A failed mandatory floor
blocks eligibility and failed terminal time is never reported as accepted TAR.
An imported `platform_observed` string is not an attestation: inspect the retained
Task/check/artifact bundle before using the report. The CLI's eligibility field
is analysis only; no runtime consumer turns it into authority.

Deterministic regression fixtures live in
`tests/orchestration/test_delivery_benchmark.py`. They prove validation and
statistics, not a productivity improvement or packaged-runtime acceptance.
