# Adaptive Delivery Implementation Plan

> Execute sequentially using executing-plans. The user explicitly forbids subagents and authorizes final canonical merge and rebuild.

**Goal:** implement the approved adaptive delivery specification through existing project governance, durable Tasks, work queue, and global admission.

**Architecture:** Queue v2 lives in the existing transactional governance JSON, retaining immutable versions, packets and event history. Tasks and server-observed checks remain authoritative; new delivery helpers validate and project that evidence without turning model claims into observations. Integration reservations use the existing global admission authority.

**Tech stack:** Python, SQLAlchemy/SQLite, FastAPI, existing runner, React/TypeScript, pytest/Vitest, signed Electron release.

## Global constraints

- One implementation owner, no subagents. Worktree `C:/FS-worktrees/adaptive-delivery-implementation-20260914`; baseline `4081a07761d231fee6bac7c2aa8b193fa358f2c4` plus approved spec commit.
- Authority and evidence eligibility precede quality, then accepted elapsed time, then cost. No weighted compensation for a mandatory failure.
- Queue v1 remains readable and completes under its old rules. No historical evidence relabelling.
- All mutations have durable Task identity and immutable packet; uncertain effects never auto-replay.
- Review is read-only and independent. Default repair bound is two across replans.
- Only accepted integrated milestones count as delivered. Predictions disclose confidence.
- Canonical source, package, live and matched benchmark claims are separate gates.
- Resource preflight refreshed 2026-09-15: C approximately 9.5 GiB, D 0.75 GiB. Native cache cleanup was authorized; protected backups and unrelated files remain intact.

## 1. Outcome and graph contracts

Files: create `omnigent/orchestration/adaptive_delivery.py`, `tests/orchestration/test_adaptive_delivery.py`; extend `omnigent/stores/project_work_queue.py`, `tests/stores/test_project_work_queue.py` and server queue publication.

Interfaces: `compile_delivery(contract, nodes, members) -> dict`; `make_packet(graph, node) -> dict`; `content_digest(value) -> str`. The compiler takes bounded JSON and authoritative roster and returns schema v2 without granting admission. Publication binds real parent/child Task IDs transactionally before packets are persisted.

- [ ] RED: missing quality floor, malformed JSON, cycle, absent milestone, forged lifecycle, self-review, scope escape, version mismatch, no independent acceptance, missing packet, stale revision; rollback creates no orphan Tasks.
- [ ] GREEN: validate immutable outcome, graph, milestones, role/quorum, duration bounds and exact packet digest; extend publication in the existing locked transaction.
- [ ] Verify `python -m pytest tests/orchestration/test_adaptive_delivery.py tests/stores/test_project_work_queue.py -q`; existing v1 remains green. Commit the contracts and consumer together.

## 2. Immutable dispatch and scheduling

Files: `omnigent/orchestration/project_work_queue.py`, new `omnigent/orchestration/delivery_scheduler.py`, `omnigent/stores/project_work_queue.py`, `omnigent/runner/project_queue.py`, `omnigent/runner/project_governance.py`; tests in corresponding suites.

Interfaces: `forecast(graph) -> dict`, `schedule(graph, observations, members) -> dict`; `queue_assignment(node)` includes the frozen packet without copying lifecycle policy. Existing delegate still owns global admission and actual launch.

- [ ] RED: accepted predecessor only, one versus several writers, overhead erases gain, missing estimates, unknown route bounded canary, stale packet/canonical base, refusal cleanup and ambiguous launch restart.
- [ ] GREEN: compute critical path with review/integration/rework tails; adapt future claims only and persist forecast/reasons; enforce packet identity at dispatch.
- [ ] Verify focused orchestration/store/runner tests; commit.

## 3. Exact-artifact integration and acceptance

Files: new `omnigent/stores/adaptive_delivery.py`, delivery evidence helpers in `omnigent/orchestration`, server queue actions, runner integration consumer, focused store/server/runner tests.

Interfaces: durable candidate publication references current Task checks; integration claim compares canonical base and holds one global reservation; completion validates trusted integrated and product checks against the resulting digest. No client `observed=true` field grants trust.

- [ ] RED: concurrent integration consumers, base drift, wrong owner, wrong attempt/digest, self-review, failed quality predicate, agent-reported check, duplicate completion, restart after possible mutation.
- [ ] GREEN: immutable candidates, blind reviewer submissions with exact identity, durable ordered integration queue and compare-and-swap; integrated/accepted separate transitions; bounded repair lineage and uncertainty reconciliation.
- [ ] Verify real store transactions and route permission tests; commit.

## 4. Capability observations and conservative routing

Files: new `omnigent/orchestration/capability_ledger.py`, persistence/observation seams in queue store; tests for selection and provenance.

Interfaces: derive append-only observations from existing Task/check/runner evidence; `route_statistics(observations, stratum) -> dict` and deterministic lexicographic selection.

- [ ] RED: model claims have zero weight, failures/rejections remain exposed, model/adapter generation isolation, confidence bounds and scarce evidence, no unbounded exploration.
- [ ] GREEN: condition observations on exact attempt/artifact/route/task class/environment; conservative quality bound, time tails, rework and calibration; one bounded reversible canary per unknown route.
- [ ] Verify focused ledger/scheduler/store tests; commit.

## 5. Project UX and runtime reachability

Files: `omnigent/tools/builtins/project_governance.py`, `omnigent/server/project_queue_runtime.py`, `omnigent/runtime/prompt.py`, `web/src/lib/projectGovernanceApi.ts`, `web/src/shell/AdaptiveDeliveryPanel.tsx`, `web/src/shell/ProjectTeamPanel.tsx`, adjacent tests and generated API schema if affected.

- [ ] RED: user-visible states, accepted-only progress, exact task/evidence/blocker links, insufficient evidence label, pause/version/replan history and restart consumer.
- [ ] GREEN: expose contract, milestones, graph, integration queue/owner, writers/reviewers, forecast range/confidence and time breakdown; visible proposal diff before changes to active team.
- [ ] Verify route-to-UI tests, Vitest, types/lint and browser rendering. Commit.

## 6. Matched evaluation and delivery

Files: `qa/adaptive_delivery/` deterministic isolated benchmark driver, fixtures, tests and source/package/live evidence receipt.

- [ ] Implement matched outcome/base/tools/budget/acceptance fixtures with no shared writable state; record quality, TAR, resources, user corrections and baseline origin. Require ten terminal-or-accepted observations and 95% quality non-inferiority/median TAR analysis before policy promotion.
- [ ] Run full required suites only through the documented public CI mirror after exact-diff secret gate; focused tests locally. Self-review exact commit without independent-review claims.
- [ ] Recheck ownership/clean canonical; merge reviewed commits, record ledger. No merge when required gates fail.
- [ ] Recheck build space, exclusive lock and idle sessions; preserve recoverable package/store backup; signed `scripts/desktop_release_build.ps1 -IncludeInstaller`.
- [ ] Prove canonical SHA = ledger = packaged/live SHA, signatures, health/UI/Tasks; run a new disposable representative delivery through normal APIs consistent with the no-subagent constraint. Do not resume AI Chess.
- [ ] Report measured results and unresolved acceptance gates accurately. Productivity advantage requires actual matched evidence, never pure policy tests.

## Implementation checkpoint, 2026-09-15

The source implementation now connects contract compilation, atomic parent and
child Task creation, immutable packets, real isolated Git workspaces, global
canonical scope admission, independent review, QA, canonical CAS, explicit
reconciliation and bounded repairs. New projects created through the API require
v2; existing projects retain their v1 behavior. Roster revisions retain the
protocol and capability history. Integration authority is exclusive and separate
from the owner's disjoint normal writer scope.

The observation ledger captures actual Task attempt, route/model provenance,
failures, rejection and accepted duration. Unknown models remain uncalibrated.
The scheduler prefers quality, first milestone, accepted critical path and
conservative duration; route ties use known cost last. It cannot grant a global
lease. Future assignment changes create new Tasks and packets and preserve the
old records. Two-cycle repair bounds survive renamed graph nodes.

The project panel distinguishes candidates, integration and accepted milestones;
shows quality predicates, Task/check/scope, observed route/model, critical path,
forecast assumptions, writer overhead and completed Task timing. Parallel Task
time is explicitly distinct from TAR; user wait remains unknown when unmeasured.
Pause uses the normal revision-checked API. Existing blueprint/council revision
and paused graph replacement remain the user-control paths.

The benchmark CLI and documented collection protocol are in
`qa/adaptive_delivery/`. Deterministic fixtures prove validation/statistics only.
No matched live sample, comparative productivity claim, or representative
packaged-runtime acceptance has been recorded by this implementation session.
The user's no-subagent restriction is preserved; platform-agent dogfood requires
clarification before any such launch.

Focused checks include real Git conflicts/CAS, actual command execution,
Task/store restart, global lease quarantine, current-digest review, repair and
reconciliation, v1 compatibility, authenticated routes, UI states and types.
Latest command outputs, exact self-review, CI, package and live proof are retained
under the owned coordination evidence directory. Checkboxes above describe the
original planned gates; final delivery evidence determines their acceptance.
