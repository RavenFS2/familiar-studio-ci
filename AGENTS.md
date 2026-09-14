# Familiar Studio agent guidance

> Verified: 2026-09-13. Resolve volatile state live; do not trust stored SHA,
> host, worker-count, or gate snapshots.

## Sources of truth

- Repository workflow: `CONTRIBUTING.md`; security: `SECURITY.md`.
- Coordination rules and current stage: `D:\Raven CLI\AGENTS.md` and
  `D:\Raven CLI\STAGE.md`.
- Ownership/work state: `D:\Raven CLI\LANES.md`; delivered builds:
  `D:\Raven CLI\BUILD-LEDGER.md`; decisions: `D:\Raven CLI\DECISIONS.md`.
- Before editing, re-read the exact active lane and verify branch, HEAD, clean
  status, checkout path, task scope, and build/live ownership.

## Runtime topology

- Canonical product checkout: `C:\FamiliarStudio-build`, branch
  `fix/windows-personal-release`; make changes in an isolated worktree.
- The packaged Windows desktop is the only server/UI/store/config and listens on
  `127.0.0.1:16767`.
- Ubuntu-WSL `/home/user/fs` is a harness host connected to that server for
  tmux/native adapters. It is not a second server or database.
- Historical `/home/user/fs-server:16777` is not an active target.
- Check live provenance with `python D:\Raven CLI\qa\tools\check_invariants.py`,
  Git, `/health`, `/v1/info`, `/v1/hosts`, and `/v1/tasks`.

## Focused commands

| Need | Command |
|---|---|
| List recipes | `just --list` |
| Setup | `just ensure` |
| Focused Python test | `python -m pytest path/to/test.py -q` |
| Pre-commit | `pre-commit run --all-files` |
| Lint | `just lint` |
| Desktop dev | `just electron-dev` |
| Desktop build | `just electron-build` |

Run full suites in the public mirror described by
`deploy/mirror-ci/README.md`; keep local checks focused while the platform and
workers are active. Compare unexplained failures against the same baseline SHA.

## Ownership and task lifecycle

- Record owner, exact files, acceptance, exclusions, dependencies, worktree, and
  delivery mode in `LANES.md` before the first write.
- One mutating scope has one owner. Stop before overlapping another active scope.
- A mutating worker must have a durable Task before shell/write. Missing task,
  spec, authority, or runner binding fails closed.
- Keep reviewer scope read-only; send blocking findings back to the producer.
- Do not edit another worktree, discard user changes, or clean foreign stash,
  branches, processes, artifacts, or sessions.

## Product contracts

- External integrations require a named trigger, real consumer, execution, and
  observable result. Test success, refusal, and missing dependency; retain a
  consumer-path regression test.
- Treat skills and donor systems as ideas until their actual runtime consumer is
  connected. GitHub radar and external skill installation are request-only.
- Framework lifecycle and metadata are appended in
  `omnigent/runtime/prompt.py`; do not duplicate them in portable agent prompts
  or harness adapters.
- Stores use `make_named_managed_session_maker` with semantic operation names;
  use `query_name_scope` only for distinct important subqueries.
- Keep comments about the scenario, not PR history. Deprecations name their
  intended removal version.

## Verification and delivery

- Use RED/GREEN for behavior changes; then run self-check, exact-artifact review,
  and relevant lint/type/build gates.
- Agent-reported success is not verified success. Bind acceptance to observed
  task checks and exact artifact digests; a receipt with false observation flags
  is self-reported even when its outcome says `READY_FOR_HUMAN_MERGE`.
- Report source, packaged, and live proof separately. Do not infer one from
  another.
- Done means merged when merge ownership exists. Otherwise commit a clean branch
  and hand its exact SHA to the integration owner.
- Build/install/restart/push/release require explicit ownership. Before a build,
  check shared locks and active sessions; after delivery, prove canonical HEAD =
  ledger SHA = `/v1/info.build_commit` and record commands, counts, and risks.

## Safety and pull requests

- Never expose secrets in prompts, transcripts, argv, URLs, remotes, or project
  files. Use the configured secret store and rotate disclosed credentials.
- Do not bypass policy or approvals through wrappers or obfuscation.
- Preserve every section of `.github/pull_request_template.md`; UI changes need
  visual evidence or an explicit `N/A` when genuinely non-visual.
- Finish with exact user verification steps, not only internal test claims.
