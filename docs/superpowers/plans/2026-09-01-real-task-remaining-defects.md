# Real-task remaining defects plan

> Sequential follow-up to `FS-REAL-TASK-WORKERS-01@49dbbdf4`.

## Goal

Close every platform defect confirmed by the streamer-video dogfood run while
keeping source proof, installed proof, and LIVE-RUN proof separate. Work proceeds
in bounded ownership slices because several hot files belong to existing lanes.

## Confirmed product defects

1. Windows receives the five `sys_terminal_*` schemas even though the canonical
   terminal backend rejects the platform.
2. Semantic provider failure codes are lost between an executor, adapter, runner,
   and UI, producing a generic host-setup banner.
3. Agents cannot safely observe a workspace-local JPG/PNG with an image-capable
   model. Browser `file://` and loopback restrictions are correct and must remain.
4. Windows has no supported long-lived process lifecycle tool. The observed
   `serve.bat` timeout itself was pipe inheritance in the agent's command, but
   the missing `start/status/logs/stop` capability makes that failure mode likely.
5. The visible bare percentage is context-window fill, not task progress. The
   calculation is correct, but the non-hover label is ambiguous.
6. Local Python tools use POSIX `pass_fds` unconditionally in their plain
   subprocess tier. Windows raises before the child starts, so a tool can be
   registered and advertised yet every invocation fails.

## Not product execution defects

- The video agent's visual `PASS` without image-capable observation was an agent
  claim defect. The Polly contract was corrected in `49dbbdf4`; a typed visual
  receipt remains part of the image-observation slice.
- The three-minute shell timeout correctly honored the requested deadline; it is
  not evidence of a global platform timeout bug.

## Slice A: truthful terminal schema admission

Owned now by `FS-REAL-TASK-CAPABILITY-02`.

1. RED: a spec with `terminals:` on an unsupported platform advertises no
   `sys_terminal_*` tools; supported-platform control still advertises all five.
2. Gate `_register_terminal_tools` on canonical
   `omnigent._platform.native_terminals_supported()` before registry lookup.
3. Focused manager tests, surrounding manager suite, Ruff, scoped Pyrefly,
   diff-check, commit, and independent read-only review.

## Slice B: preserve semantic failure codes

Blocked from mutation until `FS-PLANNER-SPLIT-01` releases `runner/app.py` or a
new worktree is based on its immutable candidate.

1. RED across executor-adapter-runner normalization: typed failure code survives
   and auth/rate-limit/provider-unavailable failures do not become `runner_error`.
2. Extend the typed error carrier without changing retry behavior fixed in
   `49dbbdf4`; preserve code in the runner failure payload.
3. Map only known semantic codes to accurate UI copy; unknown failures retain the
   generic safe fallback. Add focused Python and web tests.

## Slice C: secure workspace image observation

1. Design a workspace-scoped read-only tool; do not relax browser URL policy.
2. RED traversal, symlink escape, unsupported MIME, oversized/decompression-bomb,
   nonexistent file, and non-image cases; positive PNG/JPEG controls.
3. Return image content only to a modality-capable harness. Emit a typed evidence
   receipt carrying canonical path, MIME, dimensions, digest, and observer
   capability so visual QA cannot close from OCR/motion heuristics alone.
4. Security review and real image-capable smoke proof are mandatory before
   claiming visual readiness.

## Slice D: Windows managed process lifecycle

1. Specify stable handle semantics for `start/status/logs/stop`, detached stdio,
   process-tree ownership, restart recovery, and workspace/sandbox authority.
2. RED a long-lived HTTP server whose child inherits stdout; `start` must return
   promptly, logs remain readable, status reports alive, and stop reaps the owned
   tree without touching unrelated processes.
3. Implement behind an explicit Windows capability advertisement; preserve tmux
   tools on supported Linux/WSL runners.

## Slice E: truthful context percentage label

1. RED non-hover UI text requiring `Context`/localized equivalent beside the
   percentage.
2. Change copy only; do not invent task-completion progress from heuristics.
3. Run focused component tests and visual snapshot review.

## Slice F: Windows local Python tool transport

Discovered while running the full Slice A manager suite and reproduced unchanged
at `49dbbdf4` (`AssertionError: pass_fds not supported on Windows`).

1. Preserve the fd-3 protocol on POSIX and use the already-supported prefixed
   stdout protocol on Windows, where descriptor passing is unavailable.
2. RED/verify success, exception, crash isolation, secret stripping, stdout noise,
   oversized/malformed response, and concurrent invocation behavior on Windows;
   retain a mocked POSIX control proving fd-3 remains selected there.
3. Run the local-tool and manager suites, Ruff, scoped Pyrefly, diff-check, then
   commit and independently review the bounded slice.

## Acceptance boundary

Each slice ends with a committed immutable candidate and independent review.
No slice claims installed/runtime readiness until an integration owner merges,
rebuilds/installs the clean candidate, and performs an authorized isolated live
scenario. Active ownership in `LANES.md` always wins over this plan.
