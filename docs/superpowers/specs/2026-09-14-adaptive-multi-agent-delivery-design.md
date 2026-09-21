# Adaptive Multi-Agent Delivery Design

**Status:** Approved in conversation on 2026-09-14; written specification
awaiting user review before implementation planning.

**Amends:**
`2026-08-03-universal-multimodel-team-orchestration-design.md` and
`2026-08-30-universal-orchestration-omnigent-port-addendum.md`.

## Decision

Familiar Studio project execution uses an **Adaptive Critical-Path Team**. Every
project-mode run is multi-agent, but the control plane creates parallel writers
only when their work is independent and their predicted reduction in time to an
accepted result exceeds their coordination and integration cost.

The objective is lexicographic:

1. preserve authority, safety, and evidence eligibility;
2. maximize the probability of satisfying the project's explicit quality
   floor;
3. minimize predicted time to the accepted integrated result;
4. use cost only as a constraint and final tie-breaker.

Agent count, token throughput, branch commits, worker-reported success, and the
time to the first partial artifact are diagnostic signals. None is the delivery
objective.

This document narrows the standing universal orchestration design for project
delivery. It does not weaken its deterministic control plane, durable identity,
provider and host admission, write-scope leases, task-profile authority,
independent review, or platform-observed evidence requirements.

## Problem

The current platform can delegate durable tasks and execute a bounded DAG, yet
a project can still spend substantial time producing disconnected branch-local
work. A project such as AI Chess Learning exposed the failure mode:

- agents were dispatched before a useful vertical delivery path was stable;
- partial implementations accumulated outside the canonical runnable revision;
- ownership and integration were implicit;
- review, QA, and worker completion were not consistently bound to the exact
  integrated artifact;
- adding workers increased coordination, merge delay, and rework without
  shortening the critical path;
- the platform could report activity without proving progress toward a result a
  user could run and accept.

The missing subsystem is not another swarm template. It is a deterministic
delivery policy that decides which roles are needed, which work is truly
parallel, who may write, when integration occurs, and whether each additional
agent improves the predicted accepted finish time.

## Goals

1. Require meaningful multi-agent participation in every project-mode run.
2. Keep one runnable integrated revision as the project's delivery truth.
3. Produce a useful runnable vertical milestone as early as the dependency graph
   permits.
4. Protect a mandatory, explicit quality floor before optimizing elapsed time.
5. Adapt team composition, writer count, routing, and work order from observed
   performance rather than static role counts.
6. Replan after material evidence while preserving durable task identity and
   never replaying an ambiguous mutation.
7. Measure whether multi-agent execution actually improves quality and elapsed
   time against an isolated single-agent control.

## Non-goals

- Maximizing roster size, simultaneous CLI turns, tokens, or branch commits.
- Instantiating the original 102-seat game example for ordinary projects.
- Replacing global durable admission, project governance, Tasks, acceptance
  checks, Delivery Receipts, or scope leases with a second control plane.
- Letting an LLM grant authority, reserve capacity, integrate its own work, or
  declare its own evidence verified.
- Allowing several writers on overlapping canonical scopes.
- Treating a single-agent control as an allowed production project topology.
- Automatically trading away a quality-floor requirement for speed or cost.
- Claiming live productivity improvement from source tests alone.

## Relationship to the Universal Orchestration Ladder

Ordinary conversation that has no project, durable work graph, mutation, or
deliverable may retain the existing Solo Conversation path. Once Familiar
Studio creates a project-mode run, the minimum effective team is:

- one accountable Lead; for a small project the same durable identity may later
  take the Primary Implementer assignment only through an explicit blueprint
  version and role transition at a safe checkpoint;
- one Primary Implementer with a bounded writer scope when mutation is needed;
- one Independent Reviewer that is not the writer and remains read-only;
- one QA/Acceptance role, which may be the reviewer for low-risk work but cannot
  self-verify its own authored artifact;
- one Integration Owner. For a one-writer project the Primary Implementer may
  also be Integration Owner; the independent acceptance role remains separate.

The Lead identity never holds read-only lead authority and writer authority at
the same time. Thus a small project may use two agent identities and one writer
while still being genuinely multi-agent. More identities are added only for a
distinct capability, an independent judgement, a critical-path reduction, or
an applicable review quorum.

## Chosen Architecture

Three approaches were considered:

1. **Fixed multi-agent template.** Predictable but wasteful; it creates idle or
   conflicting roles and ignores project topology.
2. **Free-form swarm.** Maximizes apparent parallelism but makes ownership,
   integration, recovery, and evidence non-deterministic.
3. **Adaptive Critical-Path Team.** Uses a mandatory multi-agent control loop
   and conditionally scales writers around an explicit delivery graph.

The third approach is selected. Models propose Outcome Contracts, graph changes,
or staffing changes. Deterministic services validate, version, admit, lease,
observe, integrate, and measure them.

## Roles and Authority

### Lead Architect

The Lead turns the user's goal into the Outcome Contract, Vertical Milestones,
and initial Delivery Graph. The role owns prioritization and requests replans
and is strictly read-only. In a small project the same durable identity may
later become the Primary Implementer only after its lead assignment is made
dormant at a safe checkpoint and a new blueprint version grants a bounded
writer Task. The role transition is auditable and does not remove independent
review.

### Primary Implementer

The Primary Implementer owns the end-to-end product path and normally creates
the first runnable slice. It receives only the scope required for the current
Task Packet. It is not automatically the best model or most expensive route;
selection comes from the Capability Ledger and current availability.

### Scoped Implementers

Additional writers receive non-overlapping resource scopes and immutable Task
Packets. They exist only when the scheduler proves they are eligible and
predicts a shorter accepted critical path. They do not integrate their own
branch into canonical state.

### Independent Reviewer

The reviewer evaluates the exact candidate digest against the Outcome Contract
and Task Packet. It is read-only, blind to other primary review conclusions
until its own review is recorded, and cannot repair the artifact it judged.

### QA and Acceptance

QA executes the declared product-level acceptance path in a control-plane-owned
disposable environment. It emits platform-observed checks and evidence. It does
not promote persistent artifacts. A separate authorized writer must make any
repair.

### Integration Owner

Exactly one active Integration Owner may advance the canonical project revision
at a time. It consumes only immutable candidates that passed their required
review gate, resolves explicit integration work in its own Task, and submits the
new canonical digest to integrated checks. It may be a dedicated Integration
Developer or the sole Primary Implementer. It cannot waive review or acceptance.

## Outcome Contract

The Outcome Contract is a durable, versioned record frozen before writer
dispatch. It contains:

- project and parent Task identity;
- user outcome and intended user-visible result;
- included and excluded scope;
- required runnable or inspectable artifacts;
- risk class and applicable authority profile;
- quality dimensions, their machine-checkable or human-checkable criteria, and
  mandatory minimums;
- project-level acceptance checks, including the product E2E path;
- environment and canonical workspace identity;
- budget, deadline, provider constraints, and user priorities;
- first useful Vertical Milestone;
- stop, escalation, and manual-decision conditions.

Quality is not one vague score. Each mandatory dimension has a predicate and a
minimum. All mandatory predicates form the **quality floor**. A weighted quality
score may rank already eligible alternatives or report trends, but it cannot
compensate for a failed mandatory dimension.

An Outcome Contract revision creates an immutable new version. Already leased
work finishes against its old version unless safely interrupted. Its output
cannot be promoted until a compatibility gate proves it satisfies the new
version.

## Vertical Milestones

A Vertical Milestone is a user-observable, integrated product state, not a
departmental phase. Each milestone declares:

- the user capability that becomes runnable or inspectable;
- the canonical revision it will advance;
- its minimal dependency cut through the Delivery Graph;
- its integrated acceptance checks;
- optional later refinements that are explicitly outside this milestone.

The initial graph must include a first useful milestone. “Architecture done,”
“backend done,” and “five branches ready” are not vertical milestones unless a
user can exercise the declared capability from the canonical revision.

## Delivery Graph

The Delivery Graph extends the existing durable project work queue rather than
creating an unrelated planner. It is an immutable versioned DAG whose nodes are
Work Nodes and Integration Gates.

### Work Node contract

Each Work Node contains:

- stable node and durable Task IDs;
- parent project Task and Outcome Contract version;
- capability class and risk class;
- immutable Task Packet digest;
- assigned project-agent identity and resolved route receipt;
- canonical read base and exact read/write/artifact scopes;
- dependencies and the Vertical Milestone it advances;
- expected duration distribution and confidence;
- review quorum and acceptance specification;
- current attempt, artifact or revision references, and evidence links;
- state, timestamps, blockers, and terminal reason.

The state vocabulary is:

`planned -> ready -> claimed -> executing -> self_checked -> review_ready ->`
`review_passed -> integration_queued -> integrated -> accepted`.

Alternative terminal or attention states are `rejected`, `failed`, `blocked`,
`uncertain`, `abandoned`, and `superseded`. `uncertain` never automatically
returns to `ready`; reconciliation must resolve whether execution or mutation
occurred.

### Integration Gate contract

An Integration Gate names the exact input candidate digests, expected canonical
base, Integration Owner Task, conflict policy, integrated checks, and resulting
canonical digest. A node does not advance its milestone merely by reaching
`review_passed`; it must pass through its gate and be observed on the canonical
revision.

Dependencies become ready only after the predecessor's required platform-
observed evidence is bound to its current attempt and exact integrated artifact.
Worker prose, a commit on an isolated branch, or stale acceptance from an older
attempt cannot unlock an edge.

## Immutable Task Packet

Every worker turn that can affect a deliverable receives a bounded Task Packet
generated by the control plane. It includes:

- one outcome and one durable Task identity;
- Outcome Contract and graph version;
- assigned role and capability class;
- canonical base digest;
- owned scope and explicit exclusions;
- dependencies and immutable input artifacts;
- acceptance and self-check commands or artifact predicates;
- evidence and handoff schema;
- deadline, turn bound, and stop conditions;
- integration destination and Integration Owner identity.

Framework-owned lifecycle and policy instructions remain runtime-owned. They are
not copied into user prose. A worker cannot broaden its Packet, change its Task,
declare a replacement for an uncertain attempt, or choose a new writer. Any
material change creates a new graph version and, where required, a new Task.

## Scheduling Objective

The scheduler makes two separate decisions: which ready node should run next,
and which eligible project agent should execute it.

### Eligibility gate

A candidate assignment is ineligible unless all of the following hold:

- dependencies have current-attempt platform-observed acceptance;
- the Outcome Contract, graph version, Task Packet, and authority profile agree;
- the durable Task exists and is runnable;
- the candidate route supports the required tools, modality, environment, and
  capability class;
- provider, account, host, project, and process admission can be atomically
  reserved;
- canonical global write scopes and run-local scopes do not overlap another
  active writer;
- review independence and required provider-family diversity remain possible;
- the Integration Owner and integration queue have bounded capacity for the
  predicted completion window;
- no unresolved ambiguous attempt covers the same effect or scope.

### Lexicographic selection

Among eligible choices, the scheduler orders assignments by:

1. highest conservative probability of passing the node's quality floor;
2. smallest predicted project `time_to_accepted_result`, including execution,
   review, merge wait, conflict risk, integrated tests, and likely rework;
3. lower expected resource cost.

The probability and duration estimates must expose their confidence. Unknown or
sparse history receives a conservative prior and can be explored only through a
bounded canary. `Unknown` is never treated as best, free, or unlimited.

### Critical-path planning

The scheduler calculates the current accepted critical path from remaining Work
Nodes, review gates, integration queue delay, and product acceptance. It
recalculates after:

- a Task starts, finishes, fails, rejects, or becomes uncertain;
- an observed duration materially differs from forecast;
- review finds a defect or predicts rework;
- provider/host availability, admission, or cooldown changes;
- integration conflicts or canonical drift appear;
- the user changes the Outcome Contract, priority, budget, or deadline.

Replanning changes future admissions, not history. Existing Tasks, attempts,
receipts, artifacts, dissent, and ambiguous effects remain durable.

## Adaptive Writer Count

Multi-agent operation is mandatory; multi-writer operation is conditional. A
new parallel writer may be admitted only when:

1. its scope is disjoint from every live writer under the canonical global
   scope resolver;
2. its inputs are stable enough that likely upstream churn will not erase the
   expected gain;
3. its output has an explicit Integration Gate and owner;
4. review and integration capacity are available without starving the current
   critical path;
5. the conservative predicted accepted finish time improves after including
   dispatch, context, review, merge, conflict, and rework overhead;
6. the assignment preserves the required quality confidence and quorum.

The scheduler removes or does not replace a writer when the marginal prediction
is neutral or negative. It never cancels an already mutating worker solely to
improve a forecast; it waits for a safe checkpoint or preserves the workspace
for reconciliation.

For a small tightly coupled project, the expected optimum is often one writer
plus independent planning/review/QA. For a graph with stable separable slices,
several writers may be optimal. Both satisfy the multi-agent contract.

## Canonical Integration Protocol

The canonical project revision is continuously runnable at each accepted
Vertical Milestone. Delivery follows:

`Task -> execute -> self-check -> immutable candidate -> independent review ->`
`durable integration queue -> Integration Owner -> integrated checks -> product`
`E2E -> accepted canonical revision`.

Rules:

- A writer commits or publishes only within its isolated authorized scope.
- The candidate is identified by an immutable revision or artifact digest.
- Review verdicts bind to that exact digest and current attempt.
- The durable integration queue uses compare-and-swap against the expected
  canonical base and has a single active consumer per canonical workspace.
- Base drift never causes an invisible merge. The queue creates an explicit
  rebase/integration Task or returns the candidate for bounded repair.
- The Integration Owner may combine only review-passed candidates whose scopes
  and dependency versions still match.
- Integrated checks run against the resulting canonical digest, not a writer's
  branch.
- Product-level E2E must exercise the milestone's user-visible path.
- Only then may the milestone and contributing nodes become `accepted`.

Canonical progress is the sequence of accepted integrated milestones. Branch
commits, queued candidates, and self-reported completion are visible work, not
canonical progress.

## Capability Ledger

The Capability Ledger is a durable, append-only observation stream with derived
statistics. It does not store a single global ranking for an agent. Selection is
conditioned on:

- project-agent and technical generation;
- provider family, actual observed model, effort, adapter, and tool profile;
- capability and task class;
- risk and complexity band;
- language/framework or artifact modality;
- environment fingerprint;
- reviewer or writer role.

Each observation records predicted and actual duration, accepted contribution,
quality-floor outcome, rework cycles, conflict involvement, reviewer defect
yield, evidence completeness, resource use, interruption/refusal cause, exact
Task attempt, and artifact digest.

Only server-observed events update selection statistics. Agent claims may be
retained as claims but have zero training weight. Failed, rejected, abandoned,
and uncertain attempts remain in the ledger; survivorship filtering is
forbidden.

Derived values include:

- accepted-task count and exposure;
- quality-floor pass rate with a conservative confidence bound;
- median and tail time to accepted contribution;
- rework and integration-conflict rates;
- review yield: confirmed material findings per review and false-block rate;
- forecast calibration error;
- contribution rate: accepted integrated output divided by admitted work.

Recent compatible observations receive more weight than stale observations, but
decay never deletes audit history. Model or adapter changes create a new stratum
and may inherit only a conservative prior.

### Cold start and canaries

An unknown route may receive one bounded, reversible, low-risk canary when it
has the required tools and authority. A canary cannot own the only critical-path
copy of irreversible work, satisfy an independent quorum for itself, or widen
admission. Its observed result updates the ledger. Failure preserves partial
work for inspection and reassigns the graph node without replaying an ambiguous
effect.

## Review and Repair

Risk-based review quorum remains governed by the universal design. This
specification adds delivery timing and exact integration binding:

- the writer's self-check is required but is not independent review;
- review starts as soon as an immutable candidate is available, not at the end
  of a whole project wave;
- objective failures block integration;
- subjective disagreement is preserved for synthesis and does not disappear
  behind a generic veto;
- a rejection creates a bounded Repair Node with the defect lineage and exact
  evidence;
- the default two-cycle repair bound remains in force across replans;
- repeated defect signatures pause the lineage for a stronger replan or user
  decision.

The scheduler accounts for reviewer latency and reviewer yield. Adding reviewers
that do not improve the required confidence or catch material defects is not
free parallelism.

## Failure, Recovery, and Reassignment

- **Pre-start refusal:** release all acquired reservations and select another
  eligible assignment.
- **Provider or host loss before mutation:** preserve the Task attempt and
  dispatch receipt; resume only when the no-effect boundary is observed.
- **Writer lost after possible mutation:** mark `uncertain`, preserve its
  workspace, reconcile files/processes/Task evidence, and never replay
  automatically.
- **Partial usable artifact:** bind it to the failed attempt as an immutable
  input for a new bounded continuation Task. Do not impersonate the old agent.
- **Review rejection:** create a Repair Node, retain findings and lineage, and
  re-review the new exact digest.
- **Integration conflict:** create an Integration Repair Task owned by the
  Integration Owner or another explicitly admitted integration writer.
- **Acceptance failure:** canonical revision does not advance; preserve the
  failing candidate and observed product evidence, then replan.
- **Deadline or budget pressure:** reduce optional scope or request a user
  decision. Never silently lower a mandatory quality predicate.
- **Outcome Contract change:** version the contract and graph; reconcile active
  work at a safe checkpoint.

## Measurement Contract

### Primary measures

**Quality Floor Pass** is true only when every mandatory project predicate has
current, correctly sourced evidence bound to the accepted canonical digest.

**Time to Accepted Result (TAR)** starts when the server freezes the approved
Outcome Contract and transitions the parent project Task to `running`. It ends
when the target Vertical Milestone or final project result reaches `accepted`
on the canonical revision. Pauses waiting for a required user decision are
reported separately but are not silently removed from wall-clock TAR.

These measures are shown together. A shorter run that fails the quality floor
does not beat a longer accepted run.

### Diagnostic measures

- time to first runnable accepted milestone;
- predicted and actual accepted critical-path length;
- execution, review, merge-wait, integrated-test, and user-wait time;
- coordination overhead and context setup time;
- admitted writer count and useful parallelism;
- rework cycles and rejected candidates;
- integration conflict frequency;
- reviewer yield and false-block rate;
- accepted contribution by agent, route, capability, and task class;
- provider refusals, cooldown, unknown telemetry, and admission wait;
- resource cost and forecast error.

**Parallel efficiency** is
`single_writer_baseline_time / sum(parallel_writer_execution_time)`. The report
also shows speedup as `single_writer_baseline_TAR / multi_agent_TAR` and the
effective writer count as total writer execution time divided by multi-agent
wall time. All three disclose whether the baseline is measured or predicted.
They are diagnostic only and cannot replace TAR or quality.

### No fake progress

The UI and metrics distinguish:

- `working`: an admitted Task is executing;
- `candidate ready`: a self-checked immutable artifact exists;
- `review passed`: the candidate passed its quorum;
- `integrated`: checks passed on a new canonical digest;
- `accepted`: project-level acceptance passed on that digest.

Only `accepted` advances delivered progress. The other states remain visible so
the user can diagnose where time is being spent.

## Single-Agent Control and Policy Learning

Single-agent execution is an evaluation control, not a production project mode.
Familiar Studio compares policies only in isolated, equivalent environments:

- identical Outcome Contract, starting revision, tools, and resource limits;
- no shared mutable workspace or cross-run evidence leakage;
- blind evaluation of exact final artifacts;
- the same quality floor and acceptance harness;
- wall-clock TAR, resource use, and user corrections recorded separately.

Controls may use deterministic fixtures, replayable benchmark projects, or two
fresh equivalent tasks. They must not duplicate irreversible external effects.

A default scheduling policy is promoted for a task class only after at least ten
comparable accepted-or-terminal observations and a 95% confidence analysis shows
that it is non-inferior on quality and improves median TAR. Hard quality-floor
failures have zero tolerance. A scalar rubric may use at most a two-percentage-
point non-inferiority margin when the Outcome Contract permits it. Until this
gate is met, policy changes remain experiments with visible confidence.

The online scheduler may still adapt within current safety bounds from each
observed event; the promotion rule governs durable defaults and product claims.

## User Experience

The project surface shows:

- current Outcome Contract version and quality floor;
- current and next Vertical Milestone;
- Delivery Graph with the accepted critical path highlighted;
- each node's owner, Task, scope, route, state, evidence, and blocker;
- the single Integration Owner and durable integration queue;
- active writers versus planning, review, QA, and dormant agents;
- predicted TAR range, confidence, and major assumptions;
- time already spent in execution, review, integration, rework, admission, and
  user wait;
- projected benefit or overhead from each proposed additional writer;
- actual multi-agent benefit versus the relevant single-agent baseline when
  enough evidence exists.

The user may pause, change priority, revise scope, or reject a proposed team
delta. Natural language produces a visible graph or blueprint diff. It never
directly mutates an active team or bypasses safe checkpoints.

The UI must say `insufficient evidence` when a comparison is underpowered. It
must not display speculative percentage gains as measured productivity.

## Deterministic Data Flow

1. The Lead proposes an Outcome Contract and first Vertical Milestone.
2. The control plane creates the draft parent project Task, binds its identity
   into the contract, validates authority, freezes the contract, and atomically
   transitions the parent Task to `running`.
3. The Lead proposes a Delivery Graph and Task Packets.
4. The graph compiler validates bounded JSON, acyclicity, scopes, acceptance,
   quorum, and integration ownership, then durably creates child Tasks.
5. The scheduler evaluates ready nodes against the Capability Ledger and global
   admission, calculates the accepted critical path, and atomically claims work.
6. Writers execute in isolated scopes and publish immutable self-checked
   candidates.
7. Independent reviewers and QA submit digest-bound evidence.
8. The Integration Owner consumes the durable integration queue with canonical
   compare-and-swap.
9. Integrated and product-level checks bind to the resulting canonical digest.
10. Accepted observations update milestones, TAR, and the Capability Ledger.
11. Any material event triggers a deterministic replan proposal for future work.

## Persistence and Compatibility

The first implementation must extend current entities and consumers:

- durable Tasks remain the identity and acceptance authority for each Work Node;
- the current project governance store remains the project organization and
  reservation authority;
- `project_work_queue` remains the initial DAG substrate and gains versions,
  Task Packet references, milestone/gate nodes, estimates, and integration
  states;
- global admission remains the sole provider/host/scope reservation authority;
- acceptance checks and Delivery Receipts remain distinct and preserve their
  provenance semantics;
- existing queue v1 graphs are readable and complete under their old rules;
- migration never re-labels historical agent-reported success as
  platform-observed or accepted.

The Delivery Graph may cache projections for UI and scheduling, but the
authoritative transitions must be transactional and reconstructable after
restart from the durable store. In-memory reservations or chat history cannot
decide ownership, readiness, or completion.

## Security and Safety Invariants

1. A model proposes; deterministic code grants authority and admission.
2. Every mutating worker has a durable Task and immutable Task Packet before
   shell/write.
3. At most one active writer owns a canonical global resource scope.
4. At most one Integration Owner advances a canonical workspace at a time.
5. Reviewers and QA are read-only and independent of the exact writer they judge.
6. All success, review, and integration evidence binds to exact current-attempt
   digests.
7. Unknown provider state, missing evidence, stale graph versions, or ambiguous
   mutation fail closed.
8. Replanning preserves history and cannot reset repair bounds or replay
   uncertain effects.
9. Repository content and model output are untrusted inputs and cannot alter
   policy, ledger observations, or blueprint authority.
10. Secrets and hidden reasoning are not stored in Task Packets, evidence, or
    the Capability Ledger.

## Rollout Boundaries

Implementation should be decomposed into independently reviewable vertical
slices, while preserving one final end-to-end acceptance:

1. Outcome Contract, Vertical Milestone, and versioned Delivery Graph contracts.
2. Immutable Task Packets and current queue compatibility.
3. Durable single-consumer integration queue and canonical compare-and-swap.
4. Capability Ledger observations and conservative route selection.
5. Critical-path forecasting and adaptive writer admission.
6. Exact-digest review, integrated checks, product acceptance, and recovery.
7. Project UI, metrics, and single-agent benchmark harness.
8. A live dogfood project proving quality and TAR claims on the packaged runtime.

This is an architectural decomposition, not implementation authorization. The
implementation plan must map each slice to current files, migrations, RED/GREEN
checks, integration order, ownership, and source/package/live evidence gates.

## Acceptance Criteria

The feature is not accepted until all of the following are demonstrated:

- every project-mode run uses at least two independent agent identities and has
  an independent acceptance path;
- a small tightly coupled project can select one writer without disabling
  multi-agent planning/review/QA;
- an independent graph can select several writers and prove non-overlapping
  global scopes under concurrent admission;
- every Work Node has a durable Task and immutable Task Packet before mutation;
- only current-attempt platform-observed predecessor evidence unlocks a node;
- only the single Integration Owner can advance a canonical workspace;
- restart preserves graph, reservations, queue order, candidates, evidence,
  estimates, and ownership without duplicate execution;
- lost or ambiguous writers are reconciled and never automatically replayed;
- a review-passed branch is not shown as delivered before canonical integration
  and product acceptance;
- quality-floor failure cannot be offset by speed, cost, or scalar score;
- an added writer is refused when predicted integration/rework overhead erases
  its conservative critical-path benefit;
- Capability Ledger selection uses only platform-observed exact-attempt events
  and includes failures and rejected work;
- UI predictions disclose confidence and never present insufficient evidence as
  measured gain;
- matched benchmark evidence compares multi-agent and single-agent control on
  quality, TAR, resources, and user corrections;
- one representative packaged-runtime dogfood project reaches an accepted
  runnable result with source, package, live, Task, artifact, and check
  provenance intact.

## Final Product Claim Boundary

Passing pure policy tests proves the scheduler contract. Passing integration
tests proves source composition. A successful build proves a package can be
produced. Only a representative live run on the exact packaged canonical SHA can
support a claim that Familiar Studio delivers a better result faster. Until the
matched benchmark and dogfood gates pass, the feature must be described as an
implemented adaptive delivery system, not as a proven productivity advantage.
