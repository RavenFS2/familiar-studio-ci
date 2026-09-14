---
name: fanout
description: Run independent subtasks in parallel — one git worktree and one implementation sub-agent per task, each delivering by its declared DELIVERY_MODE — then cross-review every result at its immutable SHA. polly never merges and never pushes; the human does.
---

# fanout — safe parallel execution

Use ONLY for subtasks that are parallel-safe (no shared files, no ordering
dependency).

## Procedure
1. Per task, create an isolated worktree OUTSIDE the repository, under the
   state root beside it (`<repo>` = the repository directory's name):
   `sys_os_shell("git worktree add ../.polly/<repo>/worktrees/<task_id> -b polly/<task_id>")`.
   Record the ABSOLUTE worktree path + branch in the registry at
   `../.polly/<repo>/registry.json`. Never put the worktree or the registry
   inside the repository, and confirm with `git status --porcelain` in the
   repository root that your setup left it clean.
2. Dispatch one implementation sub-agent per task, BOUND to its worktree:
   `sys_session_send(agent="claude_code"|"codex"|"opencode"|"agy"|"kiro"|"grok"|"pi", title="<task_slug>",
   args={purpose: "implement", workspace: "<absolute worktree path>",
   input: "<task + acceptance contract + DELIVERY_MODE line>"})`.
   `workspace` is what actually starts the worker inside its own tree rather
   than in your checkout, so it is required on the send that CREATES the
   session — and rejected on later sends to the same title, which keep the
   workspace the session was created with. Use a short task-based title such
   as `auth-refactor` or `fix-sse-error`, never the raw vendor name. State the
   scope and that the worker must work only inside its own worktree.
   Every `input` carries exactly one `DELIVERY_MODE: LOCAL_INTEGRATION` or
   `DELIVERY_MODE: REMOTE_PR` line — never omit it and never guess; a worker
   that receives no recognized mode stops without doing the work.
   `LOCAL_INTEGRATION` (commit in the worktree, report the full 40-hex SHA,
   push nothing) is the default; use `REMOTE_PR` only when the human asked for
   a PR or a pushed branch, and name the remote and base branch in the same
   dispatch. Every commit the worker authors must
   end with a blank line followed by the exact co-sign trailer as its final
   line — `Co-authored-by: omnigent <noreply@omnigent.ai>`.
   For a long-running `claude_code` or `codex` implementation with an explicit
   completion condition, the `input` may instead be one standalone
   `/goal <condition>` command containing that same task, worktree, acceptance
   contract, green gates, delivery mode, and reporting requirement.
   Do not use child goal mode for other workers or non-implementation purposes.
   Record each handle's `conversation_id`
   in the registry. Emit the worktree + `sys_session_send` tool calls in THIS
   turn — never end a turn having only said you will dispatch; the dispatch
   calls and their announcement go in the same turn. Dispatch the whole
   parallel-safe set, THEN (and only then) END YOUR TURN. Do not poll.
   On packaged Windows, route implementations to portable `claude_code` /
   `codex` or a proven headless worker; native-only `opencode` / `agy` / `kiro`
   require an explicitly confirmed WSL/Linux runner.
3. Each sub-agent runs autonomously and notifies you through the inbox when it
   finishes. Collect its structured result with `sys_read_inbox` and record
   what it actually delivered in the registry — the full 40-hex commit SHA in
   `LOCAL_INTEGRATION`, the PR URL plus its head SHA in `REMOTE_PR`. If the
   inbox result is empty/unclear, inspect that
   worker conversation with `sys_session_get_history` before deciding what to do
   next.
4. Send each finished task through `cross-review`, pinned to the immutable SHA
   it reported.
5. polly does NOT merge, and does not deliver on a worker's behalf. Only in
   `REMOTE_PR` is there a PR to hand over: when cross-review passes, mark the
   task ready in the registry with its PR URL and leave the merge to the
   human. In `LOCAL_INTEGRATION` the commit SHA is the deliverable — record
   the reviewed 40-hex SHA, the branch, and the worktree path, and hand those
   to the human; nothing is pushed to make it look like a PR. Never run
   `git merge` / `gh pr merge`.
6. Retire a finished worktree with `git worktree remove` followed by
   `git worktree prune` (so no stale administrative entry survives it), once
   its review is clean — and, in `REMOTE_PR`, once its PR is open, since the
   branch then also lives on the remote. In `LOCAL_INTEGRATION` the commit
   exists only here, so keep the worktree until the human has collected it.
   Never remove a worktree that still has open fix-tasks.

## Notes
- Respect the per-turn dispatch cap (enforced by policy). More tasks than the
  cap → dispatch in waves (let the running batch finish before dispatching more).
- The human can open any sub-agent in the UI's Subagents panel and read its
  conversation while it runs.
- If a running worker is wrong, runaway, superseded, or no longer useful, call
  `sys_cancel_task` with `task_id` set to the recorded `conversation_id` before
  dispatching a replacement. `claude_code` is hard-stopped; `codex` cancellation
  is best-effort until its runner-side hard-stop exists.
- A sub-agent that returns a dark or failing result: don't re-prompt it in a
  loop — re-dispatch a fresh implementation sub-agent in a clean worktree, or
  escalate to the user.
- Because polly never merges, cross-PR conflicts surface when the human merges,
  not here. Keeping each parallel task's file scope disjoint is what keeps that
  rare — honor it.
