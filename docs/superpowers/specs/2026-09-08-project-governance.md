# Chat project governance

Проверено: 2026-09-08. Approved by the user's request to implement all three systems; preparation remains chat, no new UI.

## Product contract

One chat starts a durable project organization. The existing orchestrator is its accountable chair. Three distinct model-family council members cover product, technical approach and delivery. They independently submit proposals, see the proposals only after the blind round, discuss disagreements, and the chair records a decision with dispositions for objections. A compact passport describes goal, outcome, included/excluded scope, acceptance, tools, environment preparation, resource limits and first milestone. Development delegation waits for a complete passport and council decision.

The accepted roster also contains optional specialist managers and workers. Reporting edges have a maximum depth: chair → council → manager → worker, with direct council → worker allowed. Only the assigned superior can dispatch a subordinate. Each member has project-local identity, charter/personality and bounded durable memory; changing the CLI session does not change that identity. Workers execute via the root agent's existing declared worker routes, never an invented model or expanded provider grant. Model route/family facts are resolved from actual specs by the runner, not accepted from natural-language proposals.

The team is created for the project, not a fixed set of departments. Chat may revise the passport/roster at a safe point; revisions invalidate prior proposals and decisions. Scalar revision compare-and-swap prevents concurrent lost updates. Dispatch reservations bound concurrency, shared-account use and total dispatch count; ambiguity does not automatically replay a launch. Read-only coordinator roles do not acquire product-write authority from a title or prompt. Existing platform permissions remain the outer boundary.

Directory scopes also constrain structured worker writes. Scoped workers use structured file/patch tools and read-only commands; opaque commands belong to a project-wide worker with scope `.`. Such an integration/testing seat may coexist in the roster with narrower workers, but cannot run concurrently with an overlapping worker. Local-server paths receive realpath checks; foreign-host paths receive lexical ownership checks, with symlink enforcement left to the existing executing-host sandbox. This feature does not introduce a new OS sandbox or claim foreign-host symlink attestation.

The runner prepares missing assigned directories within the verified project root before dispatch. A current direct child is continued by session ID after workspace validation. A closed session or a changed dispatching parent receives a new technical session with the same project identity and durable memory. Per-dispatch limits count both new sessions and continued turns. Runtime-reported model-family changes invalidate council submissions; configured provenance alone is not a live provider availability claim.

## Implementation boundaries

Persist organization state in a dedicated SQLAlchemy table in the existing server database, with a migration and workspace-scoped store. Do not reuse Project.config (UI defaults) or policy session_state as authority. Expose an authenticated session-relative API and framework-owned tools `project_manage` and `project_delegate`. Inject instructions through capability_activation; no changes to UI, installed omni bundle, provider defaults, runtime/prompt.py or existing spec fields. Existing sessions without an organization keep their dispatch behavior.

Existing council kernels require a historical 2+2 lead/architect core. Preserve that profile; implement the explicitly approved three-role council as a separate versioned organization contract, reusing actual session transport. Council discussion consists of attributable persisted proposals and replies, not fabricated peer messages. Decisions and memory are data, not additional user authority.

## Acceptance

- Complete a three-family blind/debate/decision flow through real tool dispatch and HTTP/store code using deterministic fake harnesses.
- Reopen the database midway and recover passport, members, submissions, memory and revision.
- Reject a premature worker dispatch, wrong supervisor, cross-project member/session, duplicate family, invalid reporting edge, exhausted budget and stale revision.
- Bind actual launched sessions and retain identity across a later session; do not replay an ambiguous launch automatically.
- Framework registration reaches actual chat agents and preserves existing task lifecycle and session admission.
- No real vendor run, new test project, installed app mutation or build/install in this lane. Focused regression gates and independent artifact review only.
