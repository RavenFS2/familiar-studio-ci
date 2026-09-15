# Tool-result policy and provenance implementation plan

1. Add focused RED tests for server request correlation, transform/deny/failure handling, direct fallback, synchronous harness delivery, background inbox delivery and proxy no-double-evaluation.
2. Add `omnigent/runner/tool_result_policy.py` with strict server verdict parsing and direct `RunnerToolPolicyGate` fallback.
3. Mark `ProxyMcpManager` results as server-evaluated. Wire the helper only at `dispatch_tool_locally` and `_spawn_async_tool` delivery boundaries.
4. Remove the stale orphan baseline and invert its pinned regression test. Update the provenance recorder coverage documentation.
5. Run focused tests, Ruff, scoped Pyrefly, hot-file/orphan gates and exact diff review.
6. Rebase onto the freshest clean canonical branch, repeat focused gates, fast-forward source merge, and record source-only evidence. Do not build, install or restart.
