# Tool-result policy and provenance completion

## Problem

`RunnerToolPolicyGate.evaluate_tool_result` is the only baselined orphan policy seam. A locally dispatched builtin can return raw output to an in-process harness without `PHASE_TOOL_RESULT`; background work created by `sys_call_async` likewise enters the inbox without a result-phase verdict. The server-owned MCP proxy already evaluates both phases, so blindly gating every `execute_tool` return would double-run policies and duplicate provenance.

## Goal

Every platform-owned result delivery must have exactly one policy decision before the model can observe it:

- synchronous local dispatch evaluates before posting `tool_result` to the harness;
- background dispatch evaluates before enqueueing the completed inbox item;
- server-proxied MCP output is explicitly marked already evaluated and is not evaluated again;
- direct/no-server execution invokes the existing runner gate rather than bypassing the phase.

## Design

Create `omnigent.runner.tool_result_policy` as the small boundary between execution and delivery. It accepts the tool name, decoded arguments, raw output, optional call id, spec, conversation and server client.

When a server and conversation are available, it sends one strict `PHASE_TOOL_RESULT` request to `/v1/sessions/{id}/policies/evaluate`. `request_data` carries `name`, `arguments` and the real call/handle id. Server evaluation remains authoritative for persisted `session_state`, including the tool-provenance recorder. `ALLOW`/`UNSPECIFIED` passes the raw string or an explicit string replacement; `DENY` and `ASK` replace it with a suppression sentinel. Transport errors, non-JSON, unknown actions and non-string replacement data also suppress the raw output and log metadata only.

Without a server, the helper constructs `RunnerToolPolicyGate` from the spec and calls `evaluate_tool_result`. This gives standalone/direct execution the declared deny/transform semantics. It cannot claim durable provenance because no authoritative conversation store exists.

`ProxyMcpManager` exposes a read-only `tool_result_policy_enforced = True` marker. `dispatch_tool_locally` checks this marker: proxy output already passed the server's `/mcp` result gate, while direct `RunnerMcpManager` and builtin outputs have not. The marker is a delivery fact, not type-name inference.

`sys_call_async` evaluates its nested result inside the background task before putting the item into the inbox. Cancellation has no result payload to gate. A result-policy outage never replays the underlying tool, because a mutating action may already have completed.

## Failure and security behavior

- Raw output never accompanies a deny or an uncertain verdict.
- Result-phase `ASK` is non-interactive and suppressed after execution; no rollback is fabricated.
- Logs contain tool/session identity and failure class, never raw tool output.
- The proxy marker prevents duplicate state updates/provenance records.
- The orphan baseline entry is removed only when the static scan finds the real call.

## Acceptance

- RED/GREEN proves sync transform, sync deny, malformed/transport fail-closed, async transform, and direct runner-gate fallback.
- A proxy-marked manager proves no second `/policies/evaluate` request.
- Server request contains exact tool, arguments and call/handle correlation.
- Existing MCP proxy, async inbox and delayed sub-agent result behavior remains green.
- `lint_no_orphan_policy_seams.py` passes with no baseline entry for `evaluate_tool_result`.
- Ruff, scoped Pyrefly, hot-file ratchet and diff checks pass.

## Exclusions

No governance/DAG/admission changes, no package/runtime/config/store mutation, no build/install/restart and no live provenance claim. Source merge only.
