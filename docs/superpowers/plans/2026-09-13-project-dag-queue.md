# Durable project work queue

User authorizes implementation and source integration. Build/install/restart remain
with the global integration owner. Existing admission ownership is respected.

## Contract

The council/chair publishes a bounded acyclic task graph after its accepted decision.
Each node carries an immutable assignment, accepted member, acceptance criterion and
dependency ids. Publishing persists actual durable Tasks and graph links atomically;
queue nodes never substitute for Task identity. One active graph belongs to a project.
Only the chair may publish or pause it; supervisors can operate their own subtrees.

The server selects ready nodes deterministically (dependency success, accepted
priority/order, available member and declared resource budgets). A transaction claims
one node before launch. The claim is linked to the normal governance reservation and
child before any message; the normal global admission path remains authoritative.
No replacement admission algorithm or provider quota assumptions are introduced.

The runner invokes existing project_delegate for ready claims. It launches the ready
wave without awaiting individual worker completion. The existing Jarvis metadata
observer (normally every 15 seconds for tracked projects) reconciles Task evidence and
refills free slots through the policy checked tool broker without an LLM turn.
This is cadence-based refill, not a new completion-event bus or a live latency claim.
An unrelated slow/failed branch does not hold the whole wave. Failed
dependencies block descendants, with an observable reason. Success requires the exact
bound Task and current-attempt platform-observed passing evidence, not an idle session
or model's success message. Released capacity alone is not dependency success.

Claims, reservation ids, task ids and outcomes survive runner restart. A launch whose
delivery is uncertain is reconciled against its bound reservation/session, never
automatically repeated. Restart resumes safe unclaimed work and observation of active
work; missing dependencies and hosts are visible, not manufactured as capacity.

Explicit queue_retire cancels only never-started tasks once active/uncertain work is
reconciled, retaining the old graph and durable Tasks before a replacement plan.
History is bounded at 16 retired graphs; archive reads use queue_read with queue_id.
An unbound claim older than 300 seconds is marked uncertain, not retried. The original
in-flight bind may still complete atomically; no second begin is allowed.

## Implementation sequence

1. RED/GREEN graph validation, ready-set selection, branch isolation and immutable
   claims. Kernel remains pure and bounded (at most100 nodes and128KiB graph).
2. Persist graph and Task identities in one existing SQLite governance transaction;
   concurrency tests prove no double claim and restart retains exact identity.
3. Existing authenticated governance route exposes publish/read/pause/claim/observe;
   observed completion facts come from TaskStore, never request payloads.
4. Existing project_manage tool reaches queue adapter; normal project_delegate gains
   the narrow claim/reservation hook only after admission ownership is released or
   explicitly transferred. Hook scope must be recorded in LANES before editing.
5. Automatic completion/refill and restart consumer, actual dispatch integration tests,
   failure/uncertain delivery/restart tests; no orphan-only delivery.
6. Exact review, focused static/test gates, current-canon composition and source merge.

Measure available/active/blocked/ready separately. A registry of60 workers is not
60 executable slots. Installed multi-provider overlap and productivity require the
separate final rebuild and live project proof.
