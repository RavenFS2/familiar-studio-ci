# Real-task worker defects implementation plan

> Owner: `FS-REAL-TASK-WORKERS-01` (`codex/fix-real-task-workers-20260901`)
> Base: `046de41892ac8d68bdcc1609c8ab979b4b52d636`

## Goal

Restore useful worker dispatch from the packaged Windows topology without
pretending that native terminal harnesses are available, keep transient Claude
SDK retries non-terminal, and make durable tool cards use the actual logical
invocation identity even when the SDK callback arrives before its observation
event. In that ordering the dispatch bridge owns the durable ID because the SDK
ID does not exist at callback time; the late SDK observation must not create a
second identity.

## Boundaries

- `omnigent/runner/tool_dispatch.py` and its focused runner tests were added
  after independent review proved prompt-only routing could not determine
  native-platform readiness. The prior owner is closed and its landed commit
  is already in this lane's ancestry.
- Do not edit `omnigent/runner/app.py`.
- Do not install, merge, push, rebuild the desktop app, or run against the
  installed database/runtime in this lane.
- Preserve the fail-fast native-terminal platform gate already present in the
  base candidate.
- Use RED-GREEN tests before each product/config correction.

## Root-cause contracts

1. Polly hard-pins Codex and Claude workers to native terminal harnesses. Those
   work on the historical WSL server with `tmux`, but cannot be hosted by the
   packaged Windows runner. Codex and Claude both have portable harnesses.
2. Claude SDK `api_retry` is a provisional event. The executor currently turns
   the first retry into a terminal authentication failure and interrupts a
   stream that can recover on the next attempt.
3. The Claude MCP callback can execute before the deferred AssistantMessage
   observation. The adapter's one-way FIFO assumes the reverse order; built-in
   `ToolSearch` also enters that FIFO, shifting IDs by one call and causing the
   observed and dispatched cards to be durably emitted under different IDs.
   The safe boundary is actual execution provenance: `mcp__omnigent__*` is only
   a bridge candidate because policy or elicitation may deny it before its
   handler runs. Claude built-ins and connector-native tools execute internally
   and are observations only.
4. `sys_session_send` checks CLI presence but not native terminal platform
   support before creating a child. A Windows run therefore returns
   `launching`, creates durable/process side effects, and fails asynchronously.

## Task 1: pin portable Polly worker defaults

Files:

- Modify `examples/polly/agents/codex/config.yaml`.
- Modify `examples/polly/agents/claude_code/config.yaml`.
- Modify `examples/polly/config.yaml`.
- Modify `tests/e2e/omnigent/test_example_polly.py`.

Steps:

1. Add tests that require portable default harnesses, one model key per child
   config, and prompt text that does not classify
   portable Claude availability by `command -v claude` in a WSL shell.
2. Run only the new tests and capture the expected RED against the base.
3. Set Codex default to `codex` and Claude default to `claude-sdk`. Explain that
   a user may author a separate WSL/Linux native config; do not claim this
   bundle ships variants that do not exist, and do not advertise the currently
   non-round-tripping YAML `allowed_harnesses` field.
4. Remove duplicate model keys and update Polly's roster/routing instructions.
5. Re-run the focused example tests to GREEN.

## Task 2: keep provisional API retries provisional

Files:

- Modify `tests/inner/test_claude_sdk_executor.py`.
- Modify `omnigent/inner/claude_sdk_executor.py`.

Steps:

1. Replace the old first-retry-is-terminal assertion with two contracts:
   retry then successful result completes; exhausted retry stream fails with
   the preserved provider/authentication detail.
2. Run the exact new tests and record genuine RED.
3. Store retry diagnostics without breaking iteration. Promote the diagnostic
   only if the stream ends without a successful terminal result.
4. Run the new tests and the closest existing result/error tests to GREEN.

## Task 3: correlate callback-before-observation tool calls

Files:

- Modify `tests/runtime/harnesses/test_executor_adapter.py`.
- Modify `omnigent/runtime/harnesses/_executor_adapter.py`.

Steps:

1. Add deterministic tests for:
   - callback before observation;
   - built-in `ToolSearch` followed by one MCP call;
   - observation before callback (existing supported ordering);
   - repeated identical name/arguments without cross-call reuse.
2. Run the exact new tests and capture RED showing duplicate/misaligned IDs.
3. Stamp Claude prefix events as bridge candidates. Promote them to a receipt
   only after `dispatch_tool` returns; suppress that late SDK observation. If
   policy/elicitation denies before callback, or the callback raises, emit one
   durable SDK card/output instead. Keep Claude built-ins and connector-native
   tools visible as internally executed observations and out of dispatch FIFO.
4. Preserve the existing generic observe-before-callback correlation contract
   for other executors such as OpenAI Agents, and ensure a new turn clears all
   per-turn correlation state.
5. Run the new tests and the surrounding adapter suite to GREEN.

## Task 4: reject unsupported native workers before child creation

Files:

- Modify `omnigent/runner/tool_dispatch.py`.
- Modify `tests/runner/test_runner_dispatch.py`.

Steps:

1. Add Windows/unsupported-platform contracts for all native Polly worker
   harnesses and portable-success controls for `codex` and `claude-sdk`.
2. Require an actionable synchronous error before `POST /v1/sessions` or the
   first child event; keep the deeper launch fail-fast as defense in depth.
3. Run the exact admission tests and adjacent CLI/model dispatch contracts.

## Task 5: focused verification and review

1. Run focused pytest files, then collect-only counts for the exact same set.
2. Run Ruff check and format-check on owned Python files.
3. Run scoped Pyrefly on owned product modules.
4. Confirm `git diff --check`, exact owned paths, clean staged state, and no
   secret/runtime/database artifacts.
5. Commit the immutable candidate and write a coordination handoff containing
   RED/GREEN evidence, exact SHA, remaining risks, and installed-proof status.
6. Give exact diff plus this contract to an independent read-only reviewer.
   Blocking findings return as bounded TDD fixes before the lane can close.

## Acceptance

- Packaged-Windows Polly dispatch selects portable Codex/Claude by default.
- Native Codex/Claude remain possible when a separate WSL/tmux config is
  actually authored.
- Unsupported native workers fail before child-session/process side effects;
  portable Codex/Claude remain admitted on the same runner.
- A recoverable Claude SDK retry cannot create a false host failure.
- One logical MCP invocation produces one durable call identity regardless of
  callback/observation ordering; built-in tools cannot shift later IDs.
- Focused tests, Ruff, Pyrefly, diff-check, and independent review are green.
- Source readiness and installed/live readiness are reported separately.
