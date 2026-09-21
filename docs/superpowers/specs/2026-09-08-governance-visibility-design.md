# Visible project governance and reliable autonomous coordination

Проверено: 2026-09-08. User authorized implementation after Focus Sprint and explicitly requested visible protocol/council/hierarchy in the existing platform.

The chat remains the place to prepare and discuss a project. A compact collapsible team panel beside the existing chat plan makes preparation, three independent council positions, decision, managers, workers and project memory visible. It reads authoritative server state, distinguishes configured model identity from observed runtime status, and never fabricates hidden blind proposals or completed work. Normal chats without project governance remain uncluttered.

The backend must preserve independent member submissions across unrelated scheduling updates while refusing stale identity, phase, revision-of-plan and same-member writes. Server timestamps and an optional time budget provide a common deadline independent of host clocks. The existing GET state gains server_time and a privacy-filtered member_runtime projection.

Worker result retrieval gains bounded event waiting, so a model does not repeatedly poll while another agent works. Cancellation closes only the cancelled child's open lifecycle tasks as abandoned; existing terminal results remain immutable. Tool contracts describe correct state transitions, resource limits and waiting. A route preflight distinguishes configured, known unavailable and verified/unknown readiness, without treating unknown credentials or catalog listing as inference success.

Independent nodes: governance state/store/API; runner wait/cancellation; chat UI; root tool/preflight/browser reach and integration. Each producer owns a separate worktree and disjoint paths. Meaningful regressions reproduce the recorded failures before implementation. Integration requires focused Python/UI checks, a web build, independent exact-diff review and browser verification. Installed delivery follows the existing single-pipeline/idle/provenance gates.

Acceptance: a root or authorized child chat shows true protocol and team hierarchy; three parallel proposals persist despite scheduler changes; a stale reply after revise is refused; wait blocks without model polling and wakes on result/cancel/supersession; cancellation does not leave a running task; unavailable routes fail before budget consumption; UI handles missing runtime facts, null state and network failures honestly. Browser readiness limitations must be either repaired and demonstrated or explicitly reported, never hidden by observer testing.
