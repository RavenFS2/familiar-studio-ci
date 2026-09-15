# Productivity Shadow Optimization Design

**Status:** Approved section by section and approved as a written specification
by the user on 2026-09-15. The first implementation slice was narrowed before
code changes to avoid the newly discovered productivity-evaluation lane.

**Depends on:** the source delivery of `FS-TEAM-THROUGHPUT-20260915` before any
implementation integration, and a separately authorized combined rebuild before
live dogfood. The independently active `FS-PRODUCTIVITY-EVAL-20260915` owns the
QA experiment collector and corpus; this design's first implementation slice is
the non-overlapping pure orchestration core.

**Amends:**
`2026-09-14-adaptive-multi-agent-delivery-design.md`. It does not replace the
Adaptive Critical-Path Team, durable Tasks, project work queue, admission,
acceptance, or self-improvement authority audit.

## Decision

Familiar Studio will gain a fail-closed **Productivity Shadow Optimization**
loop. The loop learns from exact project evidence, diagnoses avoidable delay and
human dependency, and proposes bounded changes to delivery policy. It cannot
activate, write, or promote a policy. A candidate may become eligible for a
future matched dogfood only after deterministic validation; promotion remains a
separate owner-authorized action after the combined rebuild.

The objective is lexicographic:

1. preserve authority, safety, provenance, and every mandatory quality floor;
2. require zero routine user interventions;
3. minimize tail `time_to_accepted_result` (p95), then median
   `time_to_accepted_result`;
4. retain cost and token observations for diagnosis only, never selection.

A serious escalation is allowed only when the existing workflow classifies the
uncertainty as serious. Its waiting time remains part of end-to-end elapsed time.
No candidate may relabel an ordinary question as serious to evade the autonomy
gate.

## Problem

The adaptive delivery implementation already defines quality-first scheduling,
capability observations, accepted-path forecasting, and an offline matched-run
comparison. The active team-throughput lane makes a runnable graph and team
context non-optional. Those mechanisms do not yet form a safe learning loop:

- evidence from a completed project is not normalized into one immutable,
  independently reviewable productivity record;
- stalls, discarded work, rework, integration waits, routine questions, and
  work outside the accepted critical path are not evaluated together;
- the platform cannot turn a diagnosed bottleneck into a single-variable policy
  candidate with a stable identity;
- historical analysis and shadow forecasts are not sharply separated from
  causal evidence;
- no staged gate says when a candidate has enough evidence even to request a
  dogfood run;
- an aggregate speedup can hide a quality or autonomy failure in a task class.

Without this boundary, activity, token throughput, worker count, or a favorable
subset of completed runs can be mistaken for productivity.

## Goals

1. Define one immutable evidence contract spanning project, Task, attempt,
   queue, session, route, artifact, review, acceptance, and elapsed-time facts.
2. Produce deterministic eligibility and reason codes without trusting worker
   prose.
3. Diagnose critical-path delay, unused work, rework, stalls, integration wait,
   and user dependency by task class.
4. Generate only one-axis shadow policy candidates so future experiments have a
   meaningful causal interpretation.
5. Preserve failures, stalls, uncertain attempts, and user interventions in
   exposure.
6. Require staged evidence before a candidate can be labelled
   `READY_FOR_DOGFOOD`.
7. Keep the first implementation source-only, pure, and independent of runtime,
   store, UI, configuration, the active team-throughput file scope, and the
   sibling productivity-evaluation QA package.

## Non-goals

- Running dogfood, agents, external benchmarks, builds, installs, or restarts.
- Changing live routing, scheduling, prompts, worker count, policies, or config.
- Creating a second authoritative Task, queue, admission, or acceptance store.
- Automatically applying or promoting a candidate.
- Optimizing dollars, tokens, model prestige, agent count, or first partial
  output.
- Claiming improved productivity from source tests, historical replay, shadow
  decisions, or synthetic fixtures.
- Replacing `self_improvement_audit.py`. That module controls agent knowledge
  self-modification and protects authority-bearing surfaces; this design governs
  project-delivery policy experiments.

## Architectural Boundary

The first slice is a pure orchestration analysis vertical over exported evidence:

```text
existing exported Task/session/queue/acceptance evidence
                         |
                         v
              ProductivityRunBundle v1
                         |
              +----------+----------+
              |                     |
              v                     v
       Objective Engine       Trace Analyzer
              |                     |
              +----------+----------+
                         v
                 Shadow Policy Lab
                         |
                         v
              ShadowPolicyCandidate v1
                         |
                         v
                  Promotion Gate
              /                     \
             v                       v
       NOT_ELIGIBLE          READY_FOR_DOGFOOD
```

The policy modules perform no filesystem, database, network, subprocess, clock,
or runtime mutation. They accept mappings supplied by a caller and return
immutable records and decisions. Existing deterministic
`omnigent.orchestration.checker` is their only consumer in this slice: it exposes
read-only `productivity_run` and `productivity_shadow` kinds, making the kernels
reachable without connecting an actuator. The core does not collect live
evidence or import the sibling `qa.productivity` package. A later, separately
owned adapter may translate exported QA reports or supported platform APIs after
both parallel lanes are committed and their interfaces are stable.

## Components

### Objective Engine

`productivity_objective.py` owns immutable records, strict validation, canonical
serialization, eligibility, and ordered reason codes. It makes no policy
proposal. Its public operations answer:

- whether a run bundle is evidence-eligible;
- whether a candidate preserves quality and routine autonomy constraints;
- how eligible matched observations order by p95 and median accepted time;
- which exact facts made a result unknown or ineligible.

### Trace Analyzer

`productivity_shadow.py` derives diagnostic facts from a complete bundle:

- time on the accepted critical path;
- ready-but-not-started and integration-queue wait;
- review and rework duration;
- work whose artifact never reached an accepted milestone;
- repeated or overlapping effects;
- stalled or uncertain attempts;
- routine and serious user-intervention time;
- deviation between predicted and observed duration.

Diagnostics describe the observed trace. They do not infer a provider, model,
or harness root cause without direct evidence.

### Shadow Policy Lab

The lab maps one observed bottleneck to one bounded candidate axis. Supported
axes are:

1. DAG shape or task boundary;
2. concurrent writer/reviewer capacity;
3. worker/model assignment within existing authority and observed capability;
4. task/context packet selection or budget;
5. timeout, checkpoint, replanning, or integration order.

The initial implementation accepts an explicit base and candidate policy
projection. It does not ask an LLM to invent configuration and does not parse
free-form proposals. Natural-language proposal generation, if later desired,
must terminate at this deterministic projection boundary.

### Promotion Gate

The gate has no activation state. Before live experimentation its strongest
output is `READY_FOR_DOGFOOD`. After separately authorized matched dogfood, its
strongest output is `PROMOTION_REVIEW_ELIGIBLE`, which means only that a human
may review the candidate for a separately designed activation step. The gate
requires a valid one-axis candidate, eligible evidence, an applicable task
stratum, a predeclared evaluation plan, and enough complete matched observations
for the requested evidence stage. Runtime activation is intentionally absent
from the package API.

## ProductivityRunBundle v1

The bundle is immutable and uses strict types. Booleans are not accepted as
integers; non-finite and negative measurements are invalid. Unknown optional
measurements are `null`, never zero.

### Identity and provenance

- schema version and unique run ID;
- project, parent Task, child Task, and attempt identities;
- Outcome Contract and graph version/digest;
- policy digest and candidate arm;
- canonical start revision and isolated workspace identity;
- source, package, and live build provenance as distinct fields;
- environment, resource limits, and acceptance-harness digest;
- requested route/model and platform-observed provider/model;
- exact candidate, integrated, and accepted artifact digests.

### Outcome and evidence

- terminal state and terminal reason;
- mandatory quality predicates with observed check IDs and outcomes;
- independent review references;
- acceptance scope and exact current-attempt evidence references;
- whether the run was accepted;
- missing, conflicting, or quarantined evidence facts.

An imported string such as `platform_observed` is a claim in the bundle, not
proof by itself. Independent review of the retained Task/check/artifact bundle
remains mandatory before future dogfood evidence can authorize promotion.

### Timing

The monotonic timeline starts at contract freeze and may include:

- first admission, first mutation, and first useful integrated milestone;
- execution, review, integration, rework, queue wait, idle, and user wait;
- terminal and accepted timestamps;
- predicted bounds recorded before execution.

`time_to_accepted_result` includes every interval from contract freeze through
accepted integrated evidence. A failed, rejected, stalled, or uncertain run has
no accepted time. It remains exposure and records time to its observed terminal
or snapshot boundary; it must never be reported as a fast accepted run.

### Autonomy and waste

- count and duration of routine user interventions;
- count, classification evidence, and duration of serious escalations;
- manual actions that affected the result;
- attempts, repairs, superseded nodes, conflicts, and discarded artifacts;
- work outside the accepted critical path;
- observed worker and integration utilization.

Raw prompts, tool results, source contents, credentials, and secrets are not
embedded. The bundle carries safe aggregates, stable identifiers, and digests.

### Diagnostic resources

Tokens and cost may be present only with exact attribution provenance. Missing
or project-incomplete accounting remains unknown. Neither value participates in
eligibility, ranking, or promotion.

## Eligibility and Ordering

A run is ineligible when any of these conditions holds:

- malformed schema, time order, identity, or digest;
- missing current-attempt Task/check/artifact binding;
- missing or mismatched observed provider/model when the route requires it;
- acceptance without the full observed quality floor;
- routine user intervention;
- conflicting or unresolved mutation evidence;
- non-terminal input offered as completed dogfood evidence;
- evidence scope weaker than the requested stage.

Unknown data never improves eligibility. A later passing check cannot erase a
later-in-time failure on the same attempt. An uncertain effect cannot be replayed
to manufacture a cleaner observation.

For an eligible comparison, quality predicates are hard constraints rather than
a weighted score. Routine interventions must be zero. Serious escalation wait is
included in elapsed time. The optimizer then minimizes p95 accepted time and
uses median accepted time as the tie-breaker. Results are reported separately by
task stratum; an overall aggregate cannot authorize a candidate that regresses
an applicable stratum.

Initial task strata are `bugfix`, `feature`, `refactor`, `ui`,
`research_integration`, and `long_horizon_project`. Unknown or mixed work uses a
declared `other` stratum and cannot borrow confidence from another class.

## ShadowPolicyCandidate v1

Each candidate contains:

- schema version, candidate ID, and stable fingerprint;
- base policy digest and candidate policy digest;
- exactly one changed axis and its canonical before/after projection;
- applicable task strata, risk classes, environments, and exclusions;
- the observed bottleneck and supporting evidence references;
- predicted direction for quality, routine interventions, p95, and median time;
- confidence, assumptions, and explicit unknowns;
- predeclared matched-dogfood plan and rollback condition;
- rejected candidate fingerprints.

Two or more changed axes produce `MULTI_AXIS_CANDIDATE`. Reordering equivalent
fields cannot change the fingerprint. A previously rejected fingerprint produces
`REPEAT_OF_REJECTED_CANDIDATE`. No field may claim that the candidate is active.

Policy projections are descriptive shadow records, not authority. A candidate
that would widen tools, write scopes, delegation, sandbox, admission, approval,
or policy authority is `PROTECTED_AUTHORITY_CHANGE` unless a later, separately
approved security design creates a narrower contract. User approval of this
design is not approval of such a future authority change.

## Evidence Stages

Historical replay checks schema integrity, trace accounting, deterministic
diagnostics, and obvious constraint violations. It is never causal evidence.

Shadow observation records decisions the candidate would have made on new runs
without applying them. It can reveal applicability and disagreement with the
base policy, but it cannot prove that model behavior or elapsed time would have
changed.

Future matched dogfood uses isolated repositories from the same exact base,
Outcome Contract, tools, environment, limits, acceptance harness, and task
stratum. The base and candidate arms retain every run, failure, user action,
queue event, route receipt, and evidence artifact. A failed arm is not replaced
by a successful retry.

Default evidence stages are:

- fewer than 10 complete pairs: `INSUFFICIENT_EVIDENCE`;
- 10 complete pairs: `SMOKE_EVIDENCE`, never promotion-eligible;
- 30 complete pairs: median/autonomy analysis may be reported;
- 100 complete pairs: p95 analysis may be reported and the candidate may become
  `PROMOTION_REVIEW_ELIGIBLE` when every hard gate passes; this is not activation.

The p95 threshold may be replaced only by a stronger predeclared statistical
plan approved before observing candidate outcomes. A fixed-seed paired bootstrap
reports uncertainty; the report must not collapse failed exposure into accepted
time. A quality-floor failure or routine intervention in any applicable matched
arm blocks promotion eligibility.

## External Generalization

Internal representative Familiar Studio projects are the operational truth for
this personal platform. External suites are later generalization checks, not a
substitute for internal dogfood:

- SWE-bench Verified for professionally screened repository bug fixes;
- Terminal-Bench 2.0 through its official Harbor harness for autonomous terminal
  work;
- SWE-Lancer Diamond for real engineering and managerial work;
- SWE-EVO for long-horizon software evolution.

External adapters must preserve each suite's official environment and grader.
Benchmark-specific prompting, data leakage, task replacement, or hidden retries
invalidate the observation. The first source slice defines adapter-neutral
records only and does not download or execute these suites.

Primary references:

- [SWE-bench Verified](https://openai.com/index/introducing-swe-bench-verified/);
- [Terminal-Bench 2.0](https://www.tbench.ai/news/announcement-2-0);
- [SWE-Lancer](https://openai.com/index/swe-lancer/);
- [SWE-EVO](https://openreview.net/pdf?id=SCpCfeSLtn).

## Error Handling

Public pure functions are total over untrusted input: malformed input returns an
immutable invalid decision with ordered reason codes rather than leaking an
unexpected exception as "no objection." Internal invariant failures also return
an invalid decision at the public mapping boundary; callers never receive a
partial success record.

Core reason codes include:

- `MALFORMED_BUNDLE`;
- `INELIGIBLE_EVIDENCE`;
- `PROVENANCE_MISMATCH`;
- `MODEL_SELECTION_UNVERIFIED`;
- `MODEL_SELECTION_MISMATCH`;
- `QUALITY_FLOOR_FAILED`;
- `ROUTINE_USER_INTERVENTION`;
- `UNCERTAIN_EFFECT`;
- `NON_TERMINAL_EVIDENCE`;
- `MULTI_AXIS_CANDIDATE`;
- `PROTECTED_AUTHORITY_CHANGE`;
- `REPEAT_OF_REJECTED_CANDIDATE`;
- `INSUFFICIENT_EVIDENCE`.

Conflicting observations are quarantined and surfaced; they are not resolved by
last-write-wins. No analysis path retries a mutation, closes a Task, changes a
policy, or edits a workspace.

## Implementation File Scope

The first source implementation is bounded to:

- `omnigent/orchestration/productivity_objective.py`;
- `omnigent/orchestration/productivity_shadow.py`;
- additive productivity kinds in `omnigent/orchestration/checker.py`;
- `tests/orchestration/test_productivity_objective.py`;
- `tests/orchestration/test_productivity_shadow.py`;
- `tests/orchestration/test_checker_productivity.py`.

`FS-PRODUCTIVITY-EVAL-20260915` exclusively owns `qa/productivity/**`,
`tests/qa/test_productivity_*.py`, its corpus, and its evaluation spec/plan.
Neither parallel lane imports uncommitted code from the other.

Any need to edit another existing adaptive-delivery, queue, prompt, runner,
store, route, UI, config, or test file is a scope upgrade. Work stops for
refreshed ownership and design review. In particular, files owned by
`FS-TEAM-THROUGHPUT-20260915` remain excluded.

## RED/GREEN Contracts

Focused tests must establish:

1. self-report, missing digest, stale attempt, or missing required model
   observation is ineligible;
2. a faster candidate with a quality failure is rejected;
3. a faster candidate with a routine intervention is rejected;
4. serious escalation is allowed only with classification evidence and its wait
   remains in accepted time;
5. failed, stalled, and uncertain exposure cannot be removed from analysis;
6. unknown cost/tokens stay unknown and never affect ordering;
7. a two-axis change is invalid;
8. equivalent change sets have identical fingerprints;
9. a rejected fingerprint is detected;
10. evidence stages enforce the 10/30/100 pair boundaries;
11. conflicting evidence fails closed;
12. raw prompts, tool output, and secrets are absent from serialized records;
13. malformed public input returns deterministic reason codes;
14. the modules expose no `apply`, `activate`, runtime-write, or policy-promotion
    operation.

Verification is focused pytest followed by Ruff format/check, scoped type check,
`git diff --check`, hot-file gate, orphan-kernel gate, and exact-artifact
self-review. Full heavy suites run only through the public CI mirror when an
implementation owner reaches that gate. Source tests and synthetic fixtures do
not establish packaged, live, or productivity proof. CLI collection, real
fixture processes, and matched-run report storage belong to the sibling
productivity-evaluation lane and are not retested here.

## Delivery and Activation Order

1. Commit this design alone in the isolated design worktree.
2. Obtain explicit user review of the committed specification.
3. After the active team-throughput lane is delivered, refresh canonical HEAD,
   ownership, and changed interfaces.
4. Create a separate implementation plan and implementation lane with the exact
   scope above; keep the sibling QA evaluator read-only.
5. Deliver focused RED/GREEN source code with only the deterministic checker as
   its executable consumer and without runtime integration.
6. Integrate only under current merge ownership and record source-only proof.
7. Wait for the user's explicit combined rebuild instruction.
8. After rebuild provenance passes, wait for the user's separate dogfood
   instruction, then execute the predeclared paired runs.
9. Review exact evidence before any later proposal to connect a candidate to a
   live scheduling consumer.

No earlier step authorizes a later one.

## Risks and Mitigations

- **Goodhart pressure:** activity metrics become targets. Mitigation: only exact
  accepted outcomes, autonomy, and end-to-end time affect selection.
- **Survivorship bias:** failed runs disappear. Mitigation: terminal and stalled
  exposure is immutable and mandatory.
- **Task-mix bias:** easy work dominates averages. Mitigation: stratified
  eligibility and no cross-stratum borrowing.
- **Counterfactual overclaim:** replay is treated as causal. Mitigation:
  historical and shadow stages can never authorize promotion.
- **Tail instability:** too few samples produce an attractive p95. Mitigation:
  staged thresholds and a predeclared statistical plan.
- **Authority drift:** an optimization weakens safety to remove waiting.
  Mitigation: protected-authority rejection and no actuator API.
- **Secret leakage:** traces reproduce prompts or tool results. Mitigation: safe
  aggregates, identifiers, and digests only.
- **Concurrent integration drift:** the active team-throughput and productivity-
  evaluation lanes change adjacent interfaces. Mitigation: pure new core plus
  two additive checker kinds in an ownership-refreshed file, no imports from
  either uncommitted lane, and mandatory post-merge ownership/interface refresh
  before integration.

## Acceptance of This Design

The design is complete when it contains no placeholders or contradictory
activation claims, keeps the agreed quality/autonomy/time ordering, states that
cost and tokens are diagnostic only, preserves source/package/live boundaries,
names exact non-overlapping files and RED/GREEN contracts, and is committed on a
clean isolated branch for user review.
