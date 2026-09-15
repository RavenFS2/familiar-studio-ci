# Productivity Shadow Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a pure, fail-closed orchestration core that validates productivity
evidence and emits non-actuating one-axis shadow policy candidates.

**Architecture:** Two new I/O-free modules consume untrusted mappings at total
public boundaries. `productivity_objective.py` normalizes immutable run evidence
and applies quality/autonomy/time gates; `productivity_shadow.py` derives trace
bottlenecks and audits bounded policy projections without changing runtime state.
Two additive kinds in the existing deterministic orchestration checker provide
the executable, non-actuating consumer required by the orphan-kernel gate.

**Tech Stack:** Python 3.12, frozen dataclasses, standard-library `hashlib`,
`json`, `math`, and `statistics`; focused pytest; Ruff; Pyrefly.

**Spec:**
`docs/superpowers/specs/2026-09-15-productivity-shadow-optimization-design.md`

## Global Constraints

- Change only the two new orchestration modules, their two new focused test
  files, additive productivity kinds in `omnigent/orchestration/checker.py`, the
  new `tests/orchestration/test_checker_productivity.py`, this plan, and the
  already owned design specification.
- Do not import or edit `qa/productivity/**`, `tests/qa/**`, adaptive-delivery,
  queue, prompt, runner, store, route, UI, config, or active throughput files.
- Public mapping boundaries are total: malformed or hostile input returns an
  immutable invalid decision with canonical reason codes.
- Quality and complete current-attempt provenance are mandatory; routine user
  intervention is disqualifying; serious escalation wait stays in elapsed time.
- Cost and tokens are optional diagnostics only and never affect ordering.
- Historical/shadow evidence cannot activate a policy. The modules expose no
  apply, activate, write, promote, network, subprocess, filesystem, or clock API.
- Preserve failed, rejected, stalled, and uncertain exposure. Never replay or
  rewrite an ambiguous attempt.
- No build, live runtime, dogfood, merge, or productivity claim belongs to this
  plan.

---

### Task 1: Immutable Run Evidence and Eligibility

**Files:**

- Create: `omnigent/orchestration/productivity_objective.py`
- Test: `tests/orchestration/test_productivity_objective.py`

**Interfaces:**

- Consumes: untrusted `object` expected to be a schema-version-1 mapping.
- Produces: `evaluate_run(value: object) -> RunDecision`.
- Produces: `summarize_policy(decisions: Sequence[RunDecision]) -> PolicySummary`.
- Produces: `compare_policy_summaries(base: PolicySummary, candidate:
  PolicySummary) -> ComparisonDecision`.
- Produces: `evidence_stage(complete_pairs: int, candidate:
  PolicySummary) -> EvidenceDecision`.
- Later task consumes `ProductivityRun`, `StageTiming`, and `RunDecision`.

- [ ] **Step 1: Write failing schema and provenance tests**

Create helpers using 64-character lowercase hexadecimal digests and a complete
valid mapping. The valid shape is:

```python
def valid_run(**overrides: object) -> dict[str, object]:
    digest = "a" * 64
    value: dict[str, object] = {
        "schema_version": 1,
        "run_id": "run-1",
        "task_stratum": "bugfix",
        "task_id": "task-1",
        "attempt": 1,
        "contract_digest": digest,
        "graph_digest": "b" * 64,
        "policy_digest": "c" * 64,
        "starting_revision": "d" * 40,
        "source_revision": "e" * 40,
        "package_revision": None,
        "live_revision": None,
        "artifact_digest": "f" * 64,
        "requested_model": "model-a",
        "observed_provider": "provider-a",
        "observed_model": "model-a",
        "terminal_state": "accepted",
        "accepted": True,
        "evidence_scope": "platform_observed",
        "quality_floor": ["tests"],
        "quality_checks": [{
            "check_id": "check-1",
            "predicate_id": "tests",
            "task_id": "task-1",
            "attempt": 1,
            "artifact_digest": "f" * 64,
            "passed": True,
            "evidence_scope": "platform_observed",
        }],
        "contract_frozen_s": 10.0,
        "observed_until_s": 30.0,
        "accepted_at_s": 30.0,
        "stage_timings": [
            {"name": "execution", "duration_s": 12.0,
             "on_accepted_path": True},
            {"name": "integration_wait", "duration_s": 8.0,
             "on_accepted_path": True},
        ],
        "interventions": [],
        "conflicting_evidence": False,
        "uncertain_effect": False,
        "cost_usd": None,
        "tokens": None,
    }
    value.update(overrides)
    return value
```

Tests must prove:

```python
def test_valid_observed_run_is_eligible():
    decision = evaluate_run(valid_run())
    assert decision.outcome == ELIGIBLE
    assert decision.time_to_accepted_s == 20.0
    assert decision.run is not None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"evidence_scope": "agent_reported"}, INELIGIBLE_EVIDENCE),
        ({"artifact_digest": ""}, PROVENANCE_MISMATCH),
        ({"observed_model": None}, MODEL_SELECTION_UNVERIFIED),
        ({"observed_model": "model-b"}, MODEL_SELECTION_MISMATCH),
        ({"conflicting_evidence": True}, CONFLICTING_EVIDENCE),
        ({"uncertain_effect": True}, UNCERTAIN_EFFECT),
    ],
)
def test_provenance_and_observation_fail_closed(changes, reason):
    assert reason in evaluate_run(valid_run(**changes)).reason_codes
```

Also cover stale check attempt, mismatched artifact digest, missing quality
predicate, a later failed check, unsupported schema/stratum/state, non-finite or
negative timing, bool-as-number, accepted-without-accepted-time, and hostile
non-mapping input. Every public call returns `RunDecision`; it does not raise.

- [ ] **Step 2: Run focused tests and verify RED**

Run:

```powershell
python -m pytest tests/orchestration/test_productivity_objective.py -q
```

Expected: collection fails because
`omnigent.orchestration.productivity_objective` does not exist.

- [ ] **Step 3: Implement immutable types and total normalization**

Define these frozen, slotted dataclasses and constants:

```python
ELIGIBLE = "ELIGIBLE"
INELIGIBLE = "INELIGIBLE"

@dataclass(frozen=True, slots=True)
class QualityCheck:
    check_id: str
    predicate_id: str
    task_id: str
    attempt: int
    artifact_digest: str
    passed: bool
    evidence_scope: str

@dataclass(frozen=True, slots=True)
class StageTiming:
    name: str
    duration_s: float
    on_accepted_path: bool

@dataclass(frozen=True, slots=True)
class Intervention:
    kind: str
    duration_s: float
    classification_evidence: str

@dataclass(frozen=True, slots=True)
class ProductivityRun:
    schema_version: int
    run_id: str
    task_stratum: str
    task_id: str
    attempt: int
    contract_digest: str
    graph_digest: str
    policy_digest: str
    starting_revision: str
    source_revision: str
    package_revision: str | None
    live_revision: str | None
    artifact_digest: str
    requested_model: str
    observed_provider: str | None
    observed_model: str | None
    terminal_state: str
    accepted: bool
    evidence_scope: str
    quality_floor: tuple[str, ...]
    quality_checks: tuple[QualityCheck, ...]
    contract_frozen_s: float
    observed_until_s: float
    accepted_at_s: float | None
    stage_timings: tuple[StageTiming, ...]
    interventions: tuple[Intervention, ...]
    conflicting_evidence: bool
    uncertain_effect: bool
    cost_usd: float | None
    tokens: int | None

@dataclass(frozen=True, slots=True)
class RunDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    run: ProductivityRun | None
    time_to_accepted_s: float | None
```

Use strict helper readers that accept exact built-in types, reject booleans as
numbers, validate SHA-256 digests as 64 lowercase hex characters, accept Git
revisions as non-empty strings, require unique quality predicate/check IDs, and
sort reason codes using one canonical tuple. `evaluate_run()` wraps all parsing
and invariant evaluation in a final fail-closed boundary; malformed calls return
`(MALFORMED_BUNDLE,)` and `run=None`.

Eligibility requires current Task/attempt/artifact binding for every floor
predicate, all latest checks passing with `platform_observed` scope, matching
requested/observed model when a requested model exists, terminal accepted state,
no conflicts/uncertainty, no routine intervention, and classified serious
interventions only. A serious intervention's duration is already inside wall
time and must not be subtracted.

- [ ] **Step 4: Run focused tests and verify GREEN**

Run:

```powershell
python -m pytest tests/orchestration/test_productivity_objective.py -q
python -m ruff check omnigent/orchestration/productivity_objective.py tests/orchestration/test_productivity_objective.py
python -m ruff format --check omnigent/orchestration/productivity_objective.py tests/orchestration/test_productivity_objective.py
```

Expected: all focused tests pass and Ruff exits 0.

- [ ] **Step 5: Commit the evidence contract**

```powershell
git add omnigent/orchestration/productivity_objective.py tests/orchestration/test_productivity_objective.py
git commit -m "feat: validate productivity run evidence"
```

---

### Task 2: Policy Summaries and Staged Evidence

**Files:**

- Modify: `omnigent/orchestration/productivity_objective.py`
- Modify: `tests/orchestration/test_productivity_objective.py`

**Interfaces:**

- Consumes: immutable `RunDecision` sequences grouped by policy.
- Produces immutable `PolicySummary`, `ComparisonDecision`, and
  `EvidenceDecision`.
- Task 3 uses `EvidenceDecision` only as an output contract; it does not promote
  or activate anything.

- [ ] **Step 1: Write failing exposure, ordering, and stage tests**

Add tests proving:

```python
def test_failed_and_stalled_exposure_prevents_candidate_eligibility():
    good = evaluate_run(valid_run(run_id="good"))
    failed = evaluate_run(valid_run(
        run_id="failed", terminal_state="failed", accepted=False,
        accepted_at_s=None, quality_checks=[]))
    summary = summarize_policy((good, failed))
    assert summary.exposure == 2
    assert summary.accepted == 1
    assert summary.eligible is False


def test_cost_and_tokens_do_not_change_time_ordering():
    fast = policy_summary(times=(10, 12, 14), cost_usd=9999, tokens=999999)
    slow = policy_summary(times=(20, 22, 24), cost_usd=0, tokens=0)
    assert compare_policy_summaries(slow, fast).preferred == "candidate"


@pytest.mark.parametrize(
    ("pairs", "stage"),
    [(9, INSUFFICIENT_EVIDENCE), (10, SMOKE_EVIDENCE),
     (30, MEDIAN_EVIDENCE), (100, PROMOTION_REVIEW_ELIGIBLE)],
)
def test_staged_evidence_thresholds(pairs, stage):
    assert evidence_stage(pairs, all_green_summary()).stage == stage
```

Also prove nearest-rank p95 and median values, p95-first/median-second ordering,
stratum mismatch refusal, duplicate run IDs, quality/routine failures blocking
the strongest stage, and bool/negative pair counts returning an invalid evidence
decision rather than raising.

- [ ] **Step 2: Run the new tests and verify RED**

Run:

```powershell
python -m pytest tests/orchestration/test_productivity_objective.py -q
```

Expected: failures name the missing summary/stage types and functions.

- [ ] **Step 3: Implement deterministic summaries and stages**

Add:

```python
@dataclass(frozen=True, slots=True)
class PolicySummary:
    policy_digest: str
    task_stratum: str
    exposure: int
    accepted: int
    eligible: bool
    p95_time_to_accepted_s: float | None
    median_time_to_accepted_s: float | None
    reason_codes: tuple[str, ...]
    known_cost_usd: float | None
    known_tokens: int | None

@dataclass(frozen=True, slots=True)
class ComparisonDecision:
    outcome: str
    preferred: str | None
    reason_codes: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class EvidenceDecision:
    stage: str
    promotion_review_eligible: bool
    reason_codes: tuple[str, ...]
```

`summarize_policy()` retains every supplied decision in exposure, rejects mixed
policy/stratum identity and duplicate run IDs, and calculates time statistics
only when every exposure is eligible and accepted. Diagnostic cost/tokens are
summed only when every run provides an attributed value; otherwise they remain
`None`. `compare_policy_summaries()` requires the same task stratum and eligible
summaries, then orders by p95 and median only. `evidence_stage()` implements the
10/30/100 thresholds; the strongest stage requires an all-green eligible
candidate summary.

- [ ] **Step 4: Run focused GREEN and static checks**

Run the complete objective test file plus Ruff check/format-check. Expected:
PASS and exit 0.

- [ ] **Step 5: Commit objective ranking**

```powershell
git add omnigent/orchestration/productivity_objective.py tests/orchestration/test_productivity_objective.py
git commit -m "feat: rank shadow productivity evidence"
```

---

### Task 3: Bottleneck Diagnostics and One-Axis Shadow Candidates

**Files:**

- Create: `omnigent/orchestration/productivity_shadow.py`
- Test: `tests/orchestration/test_productivity_shadow.py`

**Interfaces:**

- Consumes: eligible or ineligible `ProductivityRun` records for diagnostics.
- Produces: `diagnose_bottlenecks(run: ProductivityRun) -> tuple[Bottleneck, ...]`.
- Consumes: untrusted base/candidate policy mappings, a `Bottleneck`, applicable
  strata/risks, and rejected fingerprints.
- Produces:
  `evaluate_shadow_candidate(base_value: object, candidate_value: object, *,
  bottleneck: Bottleneck, applicable_strata: Sequence[str], risk_classes:
  Sequence[str], rejected_fingerprints: Sequence[str] = ()) ->
  CandidateDecision`.

- [ ] **Step 1: Write failing deterministic diagnostic tests**

Tests must prove that queue/integration/rework/idle/discarded timings are sorted
by descending duration with canonical kind as tie-breaker, zero-duration facts
are omitted, accepted-path execution is not labelled waste, and diagnostics do
not invent provider/model causes.

```python
def test_bottlenecks_are_observed_and_stably_ordered():
    run = eligible_run(stage_timings=(
        StageTiming("queue_wait", 8.0, True),
        StageTiming("rework", 8.0, True),
        StageTiming("execution", 12.0, True),
    ))
    assert [b.kind for b in diagnose_bottlenecks(run)] == [
        "queue_wait", "rework"
    ]
```

- [ ] **Step 2: Write failing candidate audit tests**

Use this complete projection shape:

```python
def policy(**overrides: object) -> dict[str, object]:
    value = {
        "schema_version": 1,
        "dag_shape_digest": "a" * 64,
        "writer_limit": 1,
        "reviewer_limit": 1,
        "route_digest": "b" * 64,
        "context_digest": "c" * 64,
        "checkpoint_timeout_s": 300.0,
        "integration_order_digest": "d" * 64,
        "tool_surface_digest": "e" * 64,
        "write_scope_digest": "f" * 64,
        "delegation_digest": "1" * 64,
        "sandbox_digest": "2" * 64,
        "admission_digest": "3" * 64,
        "approval_digest": "4" * 64,
    }
    value.update(overrides)
    return value
```

Tests prove one allowed-axis change returns `VALID_SHADOW`, two allowed-axis
changes return `MULTI_AXIS_CANDIDATE`, any protected digest change returns
`PROTECTED_AUTHORITY_CHANGE`, no change returns `NO_CHANGE`, equivalent mapping
order yields one fingerprint, a rejected fingerprint returns
`REPEAT_OF_REJECTED_CANDIDATE`, malformed/hostile input returns an invalid
decision, and the module exposes no name starting with `apply`, `activate`,
`write`, or `promote`.

- [ ] **Step 3: Run the shadow tests and verify RED**

Run:

```powershell
python -m pytest tests/orchestration/test_productivity_shadow.py -q
```

Expected: collection fails because `productivity_shadow` does not exist.

- [ ] **Step 4: Implement immutable diagnostics and audit**

Define:

```python
@dataclass(frozen=True, slots=True)
class Bottleneck:
    kind: str
    duration_s: float
    evidence_refs: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class PolicyProjection:
    schema_version: int
    dag_shape_digest: str
    writer_limit: int
    reviewer_limit: int
    route_digest: str
    context_digest: str
    checkpoint_timeout_s: float
    integration_order_digest: str
    tool_surface_digest: str
    write_scope_digest: str
    delegation_digest: str
    sandbox_digest: str
    admission_digest: str
    approval_digest: str

@dataclass(frozen=True, slots=True)
class ShadowPolicyCandidate:
    fingerprint: str
    changed_axis: str
    base: PolicyProjection
    candidate: PolicyProjection
    bottleneck: Bottleneck
    applicable_strata: tuple[str, ...]
    risk_classes: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class CandidateDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    fingerprint: str
    candidate: ShadowPolicyCandidate | None
```

Allowed axes are DAG shape, writer/reviewer capacity (each separately), route,
context, checkpoint timeout, and integration order. Protected digests are tools,
write scope, delegation, sandbox, admission, and approvals. Derive changes from
full projections, never from a caller-authored diff. Canonical JSON over the
axis and before/after values produces the SHA-256 fingerprint. Catch all public
mapping-boundary failures and return `(MALFORMED_CANDIDATE,)`.

`diagnose_bottlenecks()` recognizes only declared timing names
`queue_wait`, `review_wait`, `integration_wait`, `rework`, `idle`, and
`discarded_work`. Evidence references use stable stage indexes such as
`stage_timings[1]`; no free-form causal story is generated.

- [ ] **Step 5: Run focused GREEN and static checks**

```powershell
python -m pytest tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py -q
python -m ruff check omnigent/orchestration/productivity_objective.py omnigent/orchestration/productivity_shadow.py tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py
python -m ruff format --check omnigent/orchestration/productivity_objective.py omnigent/orchestration/productivity_shadow.py tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py
```

Expected: all focused tests pass; Ruff exits 0.

- [ ] **Step 6: Commit the shadow core**

```powershell
git add omnigent/orchestration/productivity_shadow.py tests/orchestration/test_productivity_shadow.py
git commit -m "feat: audit shadow productivity policies"
```

---

### Task 3B: Wire the Deterministic Checker Consumer

**Files:**

- Modify: `omnigent/orchestration/checker.py` (productivity kinds only)
- Create: `tests/orchestration/test_checker_productivity.py`

**Interfaces:**

- Consumes: `evaluate_run`, `Bottleneck`, and `evaluate_shadow_candidate`.
- Produces: JSON-only `productivity_run` and `productivity_shadow` reports.
- Does not consume QA files and cannot apply or activate a candidate.

- [ ] **Step 1: Write failing seam tests**

Add tests proving both kinds are known, valid documents exit clean, rejected
documents exit invalid, malformed shadow envelopes fail closed, and reports are
deterministic.

- [ ] **Step 2: Observe RED**

```powershell
python -m pytest tests/orchestration/test_checker_productivity.py -q
```

Expected: failure because the checker does not yet recognize either kind.

- [ ] **Step 3: Add the smallest adapters**

Import the two pure evaluators, parse only the shadow envelope fields that are
not already total mappings, serialize stable safe fields, register both kinds,
and treat `ELIGIBLE` / `VALID_SHADOW` as clean checker outcomes.

- [ ] **Step 4: Observe GREEN and reachability**

```powershell
python -m pytest tests/orchestration/test_checker_productivity.py -q
python dev/lint/lint_no_orphan_kernels.py
```

Expected: both exit 0; no new module is unreachable from an entry point.

---

### Task 4: Exact-Artifact Verification and Source Handoff

**Files:**

- Verify only the files listed in the global scope.
- Update only this lane's progress section in `D:/Raven CLI/LANES.md`.
- Do not add a canonical delivery row because this branch has no merge ownership.

**Interfaces:**

- Consumes: the three implementation commits and approved spec.
- Produces: a clean branch SHA and exact source verification evidence.

- [ ] **Step 1: Run complete focused verification**

```powershell
python -m pytest tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py tests/orchestration/test_checker_productivity.py -q
uvx --from ruff==0.15.16 ruff check omnigent/orchestration/productivity_objective.py omnigent/orchestration/productivity_shadow.py omnigent/orchestration/checker.py tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py tests/orchestration/test_checker_productivity.py
uvx --from ruff==0.15.16 ruff format --check omnigent/orchestration/productivity_objective.py omnigent/orchestration/productivity_shadow.py omnigent/orchestration/checker.py tests/orchestration/test_productivity_objective.py tests/orchestration/test_productivity_shadow.py tests/orchestration/test_checker_productivity.py
uvx --from pyrefly==1.1.1 pyrefly check omnigent/orchestration/productivity_objective.py omnigent/orchestration/productivity_shadow.py
python dev/lint/lint_no_hot_file_growth.py
python dev/lint/lint_no_orphan_kernels.py
git diff --check 19e69a21e..HEAD
```

Expected: focused tests and scoped checks pass. Existing unrelated baseline
failures, if any, are reported against `9f94e2aa3` rather than repaired here.

- [ ] **Step 2: Perform exact-artifact self-review**

Review `git diff --stat 19e69a21e..HEAD`, `git diff 19e69a21e..HEAD --` for every
owned implementation/test file, and confirm imports contain no `qa.productivity`,
I/O, subprocess, network, runtime, store, or actuator dependency. Confirm every
spec RED/GREEN contract has a named test.

- [ ] **Step 3: Use code-review-and-quality**

Run the required review skill on the exact branch diff. Resolve blocking
findings with a new RED/GREEN commit and rerun affected gates.

- [ ] **Step 4: Record source-only handoff**

Update only the owned lane section with final commit SHA, commands, exit codes,
test count, review outcome, and explicit `NOT MERGED / NOT BUILT / NOT LIVE / NO
DOGFOOD`. Leave the worktree clean and hand the SHA to the integration owner.
