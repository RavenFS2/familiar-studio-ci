# Repeatable productivity evaluation

## Approved intent and boundary

The user approved the productivity proposal and requested execution alongside
FS-TEAM-THROUGHPUT-20260915 without subagents. This slice supplies the missing
experiment collection path in a new QA package; it does not change scheduling.
The existing adaptive delivery design's measurement contract remains authoritative.

## Deliverable

A standard-library CLI prepares isolated, identical starting workspaces for
three project classes: a persistent task-board HTTP application, a decimal-money
regression in an existing module, and an idempotent CSV customer import. Each
case has explicit functional requirements and a deterministic external checker.
The web checker covers HTTP behavior and persistence; visual/interactive browser
quality is explicitly unmeasured. This is a diagnostic corpus, not a universal
coding benchmark. Checkers are public, not a hidden or blind evaluation.

The experiment freezes its corpus/harness digest, environment description,
resource budget, repetition count and all control/candidate slots before work.
Each slot can start once from its exact prepared base. Beginning creates a
durable start record; finishing writes a one-shot evaluation intent before
executing any candidate. An interrupted finish is unresolved and never silently
replayed. All reports retain planned slots, including missing, failed and timed
out runs. Unknown cost/tokens/intervention values stay unknown.

Acceptance executes actual candidate programs in separate processes with a
deadline and sanitized environment. Only explicitly launched evaluation runs
execute code. Candidate workspaces must be disposable and trusted for local
execution: process separation is not OS sandboxing. No inherited model keys or
user configuration are needed. Evaluation output does not grant platform authority.
Snapshot candidate file digests before and after checks; code changes during
evaluation invalidate acceptance. Evaluation data lives outside the candidate.

## Evidence and measurement

Record exact experiment, harness and artifact digests, check outcomes, measured
wall-clock duration and evaluation duration. The clock starts before development
and stops after acceptance. External cost/token/human-time numbers remain
operator-reported, distinct from local artifact observations. Local receipts
are integrity checks, not signatures or server attestations. No boolean supplied
by an agent becomes a passing verdict. The suite does not label checks blind,
platform-observed or deployment-ready. No automatic policy promotion exists.

Report pass rates over all planned slots, completion/attrition counts, known
resource totals with missing counts, and paired speed ratios only for pairs
where both arms passed. Suppress an overall speedup whenever any planned pair
is incomplete or failed; always show sample count and diagnostic-only status.
Do not import into the existing blind/platform comparison through invented flags.

## Integration and validation

Consume via `python -m qa.productivity prepare|begin|finish|report` and documented
project handoff steps. Use each slot's TASK.md as the project request through
the normal admitted platform path. This source delivery launches no model,
creates no agent and mutates no platform runtime. Integration ownership stays
with the throughput lane. Unit checks cover tampering, duplicate attempts,
failure inclusion, unknown metrics and CLI behavior. Real local fixture
programs prove success and defective-product rejection, not model productivity.
