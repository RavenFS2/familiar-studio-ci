# Agent guidance

Verified: 2026-09-10. External-project integration rule (FS-COMPONENT-ACTIVATION-20260908):

- Connect every donor module/MCP to a named real consumer and trigger; source presence, registration, prompts and kernel unit tests alone are not integration proof.
- Verify success, failure and missing-dependency behavior through the actual agent/runtime path. Record command, result, commit and artifact; distinguish source tests from packaged target-host execution.
- Keep a consumer-path regression test. Removing a consumer must update the integration status and documentation; an audit on 2026-09-08 found claimed integrations whose consumer had been deleted.
- Label test-only fixtures and manual diagnostics accurately; run them through their intended workflow. Never enable red-team attack fixtures in normal runtime.
- Familiar Studio's GitHub radar is request-only: no schedules or automatic background scans.
- Design loop (2026-09-10, `FS-DESIGN-AGENT-LOOP-20260910` / `FS-FIGMA-DESIGN-KIT-20260910`): UI work goes through `load_skill frontend-design` and `fs-ui-redesign`, Playwright MCP on `127.0.0.1:18931/sse`, Figma MCP on `127.0.0.1:18932/sse`. Figma PAT stays in `%APPDATA%\Familiar Studio\backend\secrets\figma_pat` — never commit or print it. Consumer is `examples/fs-design-lab` and live `omni`.
- Temporal is an idea, not a cluster (2026-09-10, `FS-DURABLE-RUN-20260910`): orchestrators use builtin `durable_run` (activities / timers / owner signals, JSONL in workspace). Do not add a Temporal Service to the desktop.
- Zenith is an idea, not a CLI (2026-09-10, `FS-ZENITH-IDEA-20260910`): orchestrators use `mission_run` (assertions, work/validate/gate, blocking attention, refuse premature close). Do not vendor Intelligent-Internet/zenith. Workers must not receive spawn/close tools.

Guidance for AI agents (Claude Code, Copilot, Cursor, etc.) working in this
repository. See `CONTRIBUTING.md` for the full contributor workflow.

## Committing

Run the `pre-commit` hook before committing (`pre-commit run --all-files`, or
let it run on staged files via `git commit`). Fix any issues it reports so the
commit lands clean — CI runs the same checks.

## Local development shortcuts

Use `just` for common tasks; run `just --list` for grouped recipes.

- `just ensure` — install/check prerequisites
- `just run-ios` / `just run-android` — build/run mobile apps
- `just dev` / `just dev-mobile` — start the omnigent dev pod
- `just electron-dev` / `just electron-build` — Electron desktop shell
- `just lint` / `just lint-all` — run pre-commit
- `just normalize-locks` — rewrite lockfile registries to PyPI/npmjs.org

## Pull requests

When you open a pull request, fill in the repo's PR template at
`.github/pull_request_template.md` (case-sensitive on Linux — note the lowercase
filename). Keep every section and checkbox row so reviewers can skim them.

- **Summary** — what changed and why.
- **Test Plan** — how you verified it.
- **Demo** — a **video or images** showing the change. Expected on contributor
  PRs for UI / frontend changes (check the "UI / frontend change" box under
  *Type of change*) so reviewers can see the new behaviour without checking out
  the branch. Use `N/A` for non-visual changes.
- **Type of change** / **Test coverage** — check all that apply (at least one
  each).
- **Coverage notes** — required if you checked "Manual verification completed"
  or "Not applicable".

Generate the description from the actual diff and this session's context — lead
with the motivation, then the change. Don't pass a `--body` that skips these
sections.

## Finishing a task

When you finish a task, print instructions to the user on how to test it: the
commands to run, the inputs to provide, or the steps to reproduce so they can
verify the result themselves. Prefer verification that is best performed by a
human, such as concrete manual behavior checks, rather than only listing unit
test commands. Don't leave the user guessing how to confirm the work — tell
them exactly what to do.

## Finishing work in this fork (Familiar Studio)

This repository is built from one place: the canonical checkout
`C:\FamiliarStudio-build` on `fix/windows-personal-release`. The Windows
desktop backend is packaged from it and the WSL server clone
(`/home/user/fs-server`) fetches from it. **Work that is not on that branch does
not exist for the next build** — a commit left on a worktree branch, in a stash,
or as an uncommitted tree is invisible to whoever builds next and will be lost
or re-done. On 2026-09-02 an integration pass had to recover work from 40+
worktrees for exactly this reason.

**Done means merged.** Before you stop working on a task:

1. `git status` in your worktree is clean: nothing uncommitted, nothing
   untracked that belongs to the change, no `git stash` entry of yours.
2. Your branch is on top of the current canonical tip (`git log -1
   fix/windows-personal-release`; rebase or merge if it moved — never force-push
   the canonical branch) and the canonical branch is fast-forwarded to your
   commit: `git -C C:\FamiliarStudio-build merge --ff-only <sha>`. If you do not
   hold merge ownership (see `D:\Raven CLI\LANES.md`), leave the branch fully
   committed and hand the exact SHA to the owner in your LANES receipt.
3. Your receipt is written down, not only said in chat: a row in
   `D:\Raven CLI\LANES.md` and a line in `D:\Raven CLI\BUILD-LEDGER.md` with the
   SHA, the branch, what changed, the exact gate commands with their counts,
   whether canonical was fast-forwarded, and whether a desktop rebuild and/or a
   WSL redeploy is still needed.
4. If you rebuilt or redeployed: back up the installed backend first (the deploy
   scripts do), regenerate the gitignored `omnigent/_build_info.py` for the SHA you
   ship, and verify `GET /v1/info` reports that SHA as `build_commit` on every
   runtime you touched. A build whose provenance does not match its checkout is
   not a delivered build.

One mutating scope has one owner at a time; check the active LANES rows before
you edit shared files, and never rewrite another agent's branch.

## Deprecating features

When deprecating a feature, note the version in which it is expected to be
removed so we can clean it up when that version ships. Call out the deprecation
version in code (e.g. a `@deprecated` tag or comment naming the target release)
and in the PR/commit description, so there's a clear marker to act on later.

## Code comments

Keep comments short and focused on the code, not on the change history.

- **Keep them brief** — prefer one or two lines. Avoid comments longer than
  three lines; if you need more, the code likely needs refactoring or a doc
  string, not a wall of inline commentary.
- **Describe the scenario, not the PR** — explain *what* the code handles or
  *why* it exists, in terms a future reader needs. Don't reference PR numbers,
  issue numbers, or ticket IDs (e.g. `#1646`, `fixes JIRA-123`); the scenario
  should be clear without chasing external links.

## Database query names

Application stores use `make_named_managed_session_maker` and give every
session a stable semantic operation name. The session-level name must describe
the caller's intent rather than repeat SQL syntax; use a nested
`query_name_scope` only when one transaction needs distinct names for important
subqueries. Because the named session covers implicit flush and commit, don't
add an explicit `flush()` only to make a query name observable.

## Framework-owned instructions

Keep runtime lifecycle and metadata instructions separate from portable agent
instructions:

- Agent-spec and per-request instructions are user-authored. Framework-owned
  instructions are additive runtime behavior and are appended after them in
  `omnigent/runtime/prompt.py`.
- Keep the canonical instruction text and lifecycle gate in the owning framework
  module. Harness adapters should only transport the composed instructions; do
  not duplicate policy across adapters or add lifecycle metadata to `AgentSpec`.
- If framework instructions grow beyond a small ordered list, introduce a
  structured `FrameworkInstructions` value at the prompt-composition boundary.
