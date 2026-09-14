---
name: cross-review
description: Verify an implementer's diff with an INDEPENDENT, different-vendor sub-agent (diff plus contract only); turn blocking issues into fix-tasks and loop until clean.
---

# cross-review — independent verification

The implementer never signs off on its own work — a different model does, and
review is a sub-agent that returns a structured report, not a transcript
anyone needs to read through.

## Procedure
1. REVIEW IS BOUND TO AN IMMUTABLE SHA. First check the implementer's tree
   is committed: `git -C <worktree> status --porcelain` empty — uncommitted
   work is not reviewable, because the SHA you pin would not describe what is
   on disk. Then resolve the FULL 40-hex pair,
   `git -C <worktree> rev-parse <base>` and
   `git -C <worktree> rev-parse HEAD` (never an abbreviated SHA, never a
   branch name, and never `main...HEAD` — those move under the reviewer), and
   take the diff at exactly those two commits:
   `git -C <worktree> diff <base_sha> <head_sha>`. Record both SHAs in the
   registry.
2. Run the deterministic gates first — tests / lint / typecheck via
   `sys_os_shell`. If red, re-dispatch the implementer to drive it green first;
   don't involve the reviewer yet.
   If a pytest result's count must be recorded or reconciled, collect ground
   truth with `python -m pytest --collect-only -q <same files>` against the
   exact file set/command/commit the implementer reported. Never use
   `grep -c 'def test_'` as a pytest count: it counts functions, not collected
   cases, and misses parametrized case expansion.
3. Dispatch a DIFFERENT-vendor sub-agent as reviewer: pick any AVAILABLE worker
   whose vendor differs from the implementer's — `claude_code`, `codex`,
   `opencode`, `agy`, `kiro`, `grok`, or `pi` (e.g. Claude built it → any of
   `codex` / `opencode` / `agy` / `kiro` / `grok` / `pi`, and so on). Use a
   task-based title such as `review-auth-refactor`, never the raw vendor name:
   `sys_session_send(agent="claude_code"|"codex"|"opencode"|"agy"|"kiro"|"grok"|"pi", title="review-<task_slug>",
   args={purpose: "review", input: "<base_sha> <head_sha> + <the diff> +
   <the acceptance contract>.
   Review ONLY against the contract. Report blocking / non-blocking /
   suggestions. Do not edit code."})`. Give it the diff as text, with BOTH
   full SHAs named in the input so its verdict is traceable to one exact
   commit — do NOT point it at the implementer's worktree. Fetch the diff and emit the
   `sys_session_send` call in the SAME turn you decide to review — never end a
   turn having only announced "I'll load cross-review and fetch the diff" with
   no tool call (that dropped turn stalls the run; nothing dispatches and no
   inbox wake arrives). Once the reviewer dispatch is in flight, end your turn;
   collect the inbox-delivered structured report with `sys_read_inbox` when it
   returns. Use `sys_session_get_history` only to debug an empty or unclear
   review result.
4. A MOVED TREE VOIDS THE REVIEW. Before acting on the report, re-read
   `git -C <worktree> rev-parse HEAD`. If it differs from the head SHA you
   dispatched, the implementer's tree moved while the review ran and the
   review is VOID: discard the verdict and start again at step 1 against the
   new SHA. A PASS is valid ONLY for the exact SHA it was issued against, so
   every fix-task earns a fresh review instead of inheriting the old verdict.
5. The reviewer SURFACES issues; it does not fix them.
6. For each **blocking** issue: add a fix-task to the registry scoped to the
   same worktree, and send the concrete fixes back to the SAME implementer
   conversation via `sys_session_send` — reuse the original implementer's
   `agent` + `title` (or address it by `session_id`) with
   `purpose: "implement"`, so the worker keeps its worktree/branch context and
   updates its existing worktree (and, in `REMOTE_PR`, its existing PR). A
   new title would spawn a fresh worker with no memory of the task. Re-send
   the same `DELIVERY_MODE` the task was dispatched with, and do NOT re-send
   `workspace` — the session keeps the one it was created with. Then loop to
   step 1, which re-pins the new head SHA.
7. When gates are green, there are zero blocking issues, and the head SHA is
   still the one that was reviewed, the work passes review. In `REMOTE_PR`
   mark it ready in the registry with its PR URL and leave the merge to the
   human; in `LOCAL_INTEGRATION` record the reviewed 40-hex SHA, branch, and
   worktree path as the deliverable. polly does NOT merge, and does not push a
   `LOCAL_INTEGRATION` result to turn it into a PR.
8. If the contract can't be satisfied after a few loops, stop and escalate to
   the user with specifics.

## Notes
- Cross-review requires a reviewer from a DIFFERENT vendor than the implementer,
  so it needs at least two AVAILABLE workers (per polly's roster preflight). If
  only one worker — or only one vendor that can review this implementer's PR —
  is available on the machine, you CANNOT run independent cross-vendor review:
  don't dispatch a reviewer that can't boot, say so explicitly, and pull in the
  human at the plan gate.
- Give the reviewer ONLY the diff + contract — never the implementer's
  transcript or worktree. The cross-vendor independence is the whole point.
- Review is a coding sub-agent (`claude_code`/`codex`/`opencode`/`agy`/`kiro`/`grok`/`pi`) dispatched with
  `purpose: "review"` — a DIFFERENT vendor from the one that built the diff. It
  reports issues and never edits; only the implementer commits (and, in
  `REMOTE_PR`, opens a PR), so a stray reviewer edit never reaches the
  deliverable.
- Non-blocking issues / suggestions go in the registry as follow-ups; they
  don't block the deliverable.
