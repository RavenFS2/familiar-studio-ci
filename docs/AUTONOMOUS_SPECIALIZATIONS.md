# Autonomous project specializations

Familiar Studio can resolve a domain workflow to a compatible configured worker
through the existing project organization and `project_delegate` path.

The orchestrator calls `project_manage(action="catalog")` and chooses a
`task_kind` from the returned catalog based on the goal and accepted artifacts.
For a worker member it supplies `route: "auto"`; the server selects a compatible
declared route in stable name order. An explicit compatible route is also valid.
No new model account, credential or external tool is installed by selection.

```json
{
  "id": "interface-designer",
  "role": "worker",
  "task_kind": "design.ui",
  "route": "auto",
  "supervisor_id": "technical",
  "charter": "Design and validate the agreed interface",
  "scope": "design"
}
```

This member belongs in the existing `start`/`revise` payload with the project
passport, council and limits. Users do not have to author this JSON: the
orchestrator builds the organization from the goal. Existing generic members
without `task_kind` retain their behavior.

## Profiles

| Kind | Workflow | Required output categories |
|---|---|---|
| design.ui | Prototype, browser render, screenshot inspection, correction | prototype, design decisions, screenshots |
| architecture | Consumer analysis, alternatives, contracts, failure paths | decisions, interface contracts, migration plan |
| frontend | Accepted design to implementation and browser checks | implementation, screenshots, interaction evidence |
| backend | Service changes with success and failure checks | implementation, contract tests, verification evidence |
| quality | Independent review; source writes are denied | review findings and verification evidence in the task response |

Profiles have immutable version/digest snapshots stored in the project member
and each dispatch reservation. Snapshots contain no credentials or project
history. Projects have separate members, sessions and reservation records.
`project_manage read` with section `members` shows the selected profile identity.
The server ignores caller-supplied profile snapshots and resolves trusted data.
Changing a bound member's profile requires a fresh session binding.

Before reserve/bind the server rechecks structural requirements. Before dispatch
the host builds the real ToolManager schemas against a non-executable OS
environment. This check cannot run shell commands, fork a workspace or launch a
container. Ordinary runtime initialization still owns the actual environment.
The root-spec resolver works for managers whose own spec has no sibling workers.

The profile selects an already equipped worker and instructs it to use the
required tools. It does not expand filesystem/network grants or replace native
policy. Only Codex and Claude SDK image transport is declared by this change;
unverified image support on other adapters remains unknown. Browser schemas do
not prove that a desktop browser is connected. Model/account availability still
requires the existing preflight and real execution.

Unknown profile, unsupported images, missing required schemas and changed bound
identity fail closed. Tool-schema failures before reserve consume no reservation.
Once execution is uncertain, the existing Task/recovery path must reconcile it;
do not replay a mutation merely by switching the profile or executor.

## Autonomy and verification boundaries

The framework directs the orchestrator to record ordinary assumptions, choose
specializations, pass accepted artifact digests downstream and return findings
to their owner within task/project budgets. Missing authority, credentials or
resources remain explicit blockers. No user approval is requested for every
ordinary engineering choice.

Profile output/check categories are workflow requirements, not executable
validators. Existing durable Tasks and platform-observed acceptance checks still
decide completion. A screenshot file alone cannot attest visual quality. This
source slice does not add semantic design scoring, automatic installation of
missing tools, profile extensions, a new DAG scheduler or automatic deployment.

Source regression tests exercise the actual delegation function and SQLite
store, including profile persistence before the first child event. They use a
test transport for vendor execution. A packaged/live autonomous-project claim
requires a separate real project run after an authorized build/install.
