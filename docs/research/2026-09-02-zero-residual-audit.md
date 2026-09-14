# Zero-residual audit — all-work integration, 2026-09-02

Lane `FS-ALL-WORK-INTEGRATE-20260902` (`D:\Raven CLI\LANES.md`). Base
`fix/windows-personal-release@06b5349844a4fae53563f26833805fb93aebae25`, branch
`integration/all-work-20260902`, worktree `C:\FS-worktrees\integrate-20260902`.

Every ref, worktree, dirty path and orphaned checkout that could hold Familiar
Studio work was enumerated (42 worktrees of the build repo, 30 of the old
`D:\FamiliarStudio` clone, the WSL clones, the `D:\worktrees-fix` clone and its
sub-worktrees, and seven orphaned checkouts whose git metadata was pruned). The
table says what happened to each. "Superseded" always names the replacement.

## Integrated (merged into `integration/all-work-20260902`)

| Source | SHA / state | How it landed |
|---|---|---|
| `codex/zero-residual-20260902` (FS-ZERO-RESIDUAL Tasks 1–2) | `46d8c526` (2 commits) | merged as-is: RED corpus + fixes for the five blockers (reused `call_id`, intent-registry race, dossier hashing/approver, bundle planner secrets, catch-up/timer overlap) |
| Codex Task 3 ports, **uncommitted** in `D:\FS-worktrees\zero-residual-20260902` (34 files, 11:07) | committed verbatim as `85d7c9d3` | terminal completeness (641351a6), repair bound + real fixture (f88388d8), destructive corpus (74f17bb6), session-cwd (d806080d), no-renderer bridge (d3c5cf04), fs-lead NOT VERIFIED (aed02147), write-confinement slice of dd9aa34d, CLI transport error (c910f783); the polly prose variant of e8ccb6f9 was replaced by the committed branch below |
| Codex's later copy `D:\Raven CLI\FamiliarStudio-zero-residual` (11:46, 3 extra RED test files) | folded in | `is:public` query guard + test; `~` expansion in the file-tool path resolver + test; the ACP policy tests were byte-identical (modulo CRLF) to the branch below |
| `claude/compact-order-20260902` | `f0a2a55b` | clean merge |
| `claude/fs-acp-fs-policy-20260902` | `4c9f667c` | clean merge |
| `claude/shell-path-policy-hardening` | `15ed4cbb` | merged with Codex's corpus port: one argv[0] normalizer, both rm-target rules, flag-aware `_gh_severity`, opaque-runner escalation; quote tracker fixed for `\"` inside double quotes; two bypass cases moved ASK→DENY (stricter merged classifier) |
| `claude/fs-polly-config-security-20260902` | `d6dbc9bc` | merged; branch design (DELIVERY_MODE contract, `gate_pushes: true`, immutable review SHAs, per-child worktree binding) wins over Codex's uncommitted prose variant |
| `cc9f17dd` (detached, `D:\FS-worktrees\research-home-path`) | `cc9f17dd` | merged as a union with Codex's fs-research port; `load_seen`/`record_seen` keep object entries; 2026-09-01 radar report restored byte-identical (`C92B844D…B8C45E`) |
| `codex/fs-project-runtime-design-01` | `2db5e450` | clean merge (design + plan docs only) |
| `codex/flexible-coordinator-20260824` (old clone only) | `d6686007` | clean merge (design doc) |
| `codex/cloud-workflow-source-discovery` (old clone / WSL worktree) | `65cdb174` | clean merge; 157 cloud tests pass; OpenAPI unchanged |
| `codex/fs-terminal-decision-01` (Tasks 1–3) | `fbbdc8c6` | merged; migration re-identified `ze3f4a5b6c7d` → `zf4a5b6c7d8e` (the branch reused the fork's merge-revision id); fire.py keeps intent-before-dispatch AND the unserved-code rule; Task 4 (routes/OpenAPI) was never written and is not claimed |
| dogfood **F1** (uncommitted, `/mnt/d/fs-dogfood-fixes-worktrees/f1-git-status`, 2026-08-24) | `3437da6c` | three-way applied: git-status cache / single-flight / degradation for the Changes panel; +4 tests |
| `claude/kernel-execution-gap-20260901` (+ `claude/oh-kernel-attachment-20260831`) | `76817553` | merged with the author's own rollback of `autonomous_mode: true` in ten bundles (the finding that BLOCKED the review); lint replaced by the stricter branch version; orphan baseline re-frozen (24 modules the tree merged meanwhile that only a `python -m` CLI or tests reach) |
| `claude/radar-integrations-round5-20260901` (24 commits; contains `claude/radar-integrations-20260831` and `claude/learn-research-fixes-20260831`) | `01178ec9` | merged: new modules (mcp_tool_drift, provider_cooldown, evidence_tier, memory_hygiene, skill_audit, transcript_stats, usage_blocks, radar pipeline, seed journal), `secret_file_access` policy, positive-evidence solo verification, GitHub pacing, read-side `last_missed_at`. The dd9aa34d scheduler slice is dropped in favour of the canonical catch-up (FS-SCHED-CATCHUP-01 + hostrace fix + Codex's pending claim); the reflector keeps Codex's report-only design |

## Superseded (content already in the tree under another SHA)

| Ref | Replacement / evidence |
|---|---|
| `codex/fix-stop-ack-web-20260831` (4), `codex/fix-stop-ack-clients-20260831`, `codex/fix-liveness-20260831` (2), `claude/session-liveness-01`, `claude/session-stop-02`, `claude/arm-seccomp-testfix-03` = `claude/seccomp-testfix-x64ctl`, `codex/fs-acp-auto-01-honor-allow`, `claude/fs-kiro-effort-01`, `codex/cloud-patch-importer`, `claude/fs-harness-spawn-20260901@0fd18c6e`, agy `a6c05d2d` / `67001094` | `git cherry` `-`: patch-identical commits already in `fix/windows-personal-release` |
| `claude/fs-harness-spawn-20260901@36f1279e` | re-implemented as `276b7414`; `native_terminals_supported()` gate and `tests/runner/test_native_terminal_platform_gate.py` are in canonical |
| `claude/fs-agy-model-provenance-20260901@a99fdeaf` | rejected by FS-RELEASE-INTEGRATE-20260901; reviewed successor in `21b08385` (merged) |
| `codex/turn-terminal-deploy-20260827@ad81e31e`, `codex/current-turn-auth-20260828` = `codex/turn-live-compat-20260827@641351a6`, `codex/turn-boundary-completeness-20260826@1e7b62bd` | Codex's Task 3 port of the same semantics (`85d7c9d3`) |
| `dogfood-fix/f2-polly-prompt@e8ccb6f9` | `claude/fs-polly-config-security-20260902` (explicit delivery modes) |
| `dogfood-fix/f4-cli-connect-error@c910f783`, `codex/k7-o5-proof-20260824@f88388d8`, `codex/safe-autonomy-o4-negative-corpus@74f17bb6`, `grok/acp-session-cwd-fs@d806080d` | Codex's Task 3 port (`85d7c9d3`) |
| `codex/fs-stability-01-policy@96151838` | parallel implementation; `claude/fs-stability-01-antigravity-policy@44ecf492` was the one merged (PR #20) |
| `claude/radar-integrations-20260831@0d64a264`, `claude/learn-research-fixes-20260831@dd9aa34d` | ancestors of the merged round5 branch |
| FS-ACP-AUTO-01 six-test RED artifact (orphaned checkout `D:\familiar-studio-acp-auto`, base `77435043`) | 5/6 satisfied by `aeff17ac` (merged); the 6th — auto mode approving Omnigent-injected MCP tools without a card — is a product decision, see "Left out" |

## Left out, with the reason

| Item | Reason |
|---|---|
| dogfood **F7** provider-limit wait/resume (uncommitted, `/mnt/d/fs-dogfood-fixes-worktrees/f7-provider-limit-resume`) | **shipped in round 2** (`0aa0fda8`, see below). Round-1 state: only the classification half is integrated (`_normalize_turn_error` -> `provider_limit` + `resets_at`, 8 tests); the wait/auto-resume half was never wired into the turn-failure path and had no tests -- preserved as evidence, not shipped as dead code |
| FS-ACP-AUTO-01 test `test_auto_mode_allows_omnigent_mcp_tools_without_a_card` | **shipped in round 2** (`48a9cb7d`, see below). Round-1 state: still RED: `permission_mode: auto` does not pre-approve `mcp__omnigent__*` in the generic ACP executor. A permission-gate semantic the lane owner paused on; not decided here |
| `autonomous_mode: true` in the fs-lead / fs-council bundles | **re-enabled in round 2** with `trusted_commands` (`876ce803`, see below). Round-1 state: rolled back per the author's own proposal after the independent BLOCK; composed_shell rails stay |
| dd9aa34d scheduler catch-up implementation and its 7 behaviour tests | superseded by the canonical catch-up; its read-side `last_missed_epoch` and 6 tests were ported |
| round5 prompt steps telling fs-reflector to run `python -m …` CLIs | the reflector has no OS/shell tools by Codex's fail-closed design; the CLIs stay available to shell-capable callers |
| `D:\FamiliarStudio` two zero-byte iOS SVGs | known corruption, not work |
| `D:\AgentPlatformWorkspace`, `D:\AP*` | the frozen .NET stage, not the Omnigent-based platform |
| upstream `omnigent-ai/omnigent` drift (28+ commits) | a separate decision, not local work |


## Round 2 (2026-09-02, evening) — the review's blockers and the deferred work

The owner's direction after the round-1 delivery: "доработай всё что не вошло в
сборку … также исправь вот это", followed by an independent review of the
round-1 build. Same worktree and branch; every item below is a commit on
`integration/all-work-20260902` on top of `2f4c7a81`.

| Review finding / deferred item | Commit | What changed |
|---|---|---|
| Shell policy allowed `r\m -rf /`, `git -ccore.pager='!rm -rf /' -p log`, `git -c core.pager='rm -rf /' -p log`, `powershell -Command Remove-Item -Recurse`, and `read_only_os("write_text_file")` returned ALLOW | `ad0544c8` | both tokenizer readings are classified (POSIX and path-preserving), `git -c<key>=<val>` / `--config-env` / command-valued keys are opaque, PowerShell and cmd delete tiers, `_env_prefix_runs_code`; one `WRITE_TOOLS` set shared by `read_only_os`, `worktree_guard` and `path_confined_writes`. 39-command review corpus + `test_read_only_os_denies_every_unified_write_tool` |
| ACP `PHASE_TOOL_RESULT` never reached the server (bare `{"result"}` rejected, fail-open); stale fs requests executed next turn; write-then-BLOCKED; duplicate request ids; missing audit on unexpected fs failures | `48a9cb7d` | `request_data` threaded schemas → scaffold → adapter → runner proxy → `POST /v1/sessions/{id}/policies/evaluate`; acp/goose/qwen name the originating tool; ACP refuses stale requests (-32603) and duplicates (-32600), records ERROR on unexpected failures, reports write-then-deny as `ERROR "write applied; result withheld"`. FS-ACP-AUTO-01: `permission_mode=auto` runs `omnigent__`/`mcp__omnigent__` tools without a card, DENY still wins. Server test pins that the bare shape stays refused |
| Compaction: policy-DENY and normal completion still emitted ungated `CompactionComplete` | `0ceecd3a` | all three paths require a post-PreCompact `isCompactSummary` record. Probe on the unpatched tree: `success → Started, Complete, TurnComplete`; `policy_deny → Started, Complete, ExecutorError` without any summary |
| Polly: `_validated_session_workspace` accepted `C:\Windows`; binding not restored after a runner restart; portable Codex `approvalPolicy: never` + `danger-full-access` bypassed `gate_pushes`; prompt said "open its own PR" unconditionally | `268ee9a4`, `3fd7106e` | validator refuses roots, system dirs, the home dir itself and anything outside the parent's scope (its workspace, sibling `../.polly`, `OMNIGENT_SESSION_WORKSPACE_ROOTS`); a child is rebound from its session row before dispatch and before the native relay; Codex threads start `untrusted` when a policy evaluator is attached and `item/commandExecution|fileChange/requestApproval` (+ legacy names) are answered from `PHASE_TOOL_CALL` (ALLOW → accept, else decline). **Not changed:** the native Codex harness's process-wide cwd (`runner/native/orchestration.py`) — a different launch path; recorded as follow-up |
| Orphan fixes `eaa6f07b` and `9fe02ebb` missing | `b1dc6424`, `94a04e14` | `9fe02ebb` cherry-picked clean; `eaa6f07b` no longer applied and was ported by hand with its test and original authorship. Dangling-commit scan (reflog + `fsck --lost-found`) found only WIP stashes holding 2-line `.gitignore`/`uv.lock` edits |
| LANES.md row 298 control bytes | `D:\Raven CLI\LANES.md` | 12 bytes (`\e`, `\b`, `\f` written through a non-raw string) restored to their escapes; 0 control characters left |
| fs-research README "merge, do not overwrite" shown as a `>` overwrite | `47c9be9c` | `record_seen(...)` one-liner: existing keys keep their first-seen date |
| deferred: `autonomous_mode` (13 of 21 routine commands went to ASK) | `876ce803` | `blast_radius(trusted_commands=[...])`: a bare invocation starting with a bundle-trusted prefix is vouched for; never lifts DENY, the sudo/unparseable floor or a risky severity; entries naming a shell, `rm`, `sudo` or a runner are rejected at load. All ten fs-lead/fs-council bundles declare it; `test_fs_live_guardrails.py` restores the structural check and pins the 21-command sample at 0 ASK across both gates (with a non-vacuity check) |
| deferred: dogfood F7 second half | `0aa0fda8` | `waiting` + bounded auto-resume (3 attempts, refunded on a clean completion) of the captured turn body at the parsed reset time; a newer turn supersedes the resume; the parent's sub-agent bookkeeping is not failed while waiting |
| deferred: FS-ACP-AUTO-01 sixth case | `48a9cb7d` | see the ACP row |
| "остальное": memory_hygiene / skill_audit for fs-reflector | — | not exposed as builtins: the reflector has no shell by Codex's fail-closed design and the round-5 modules remain `python -m` CLIs for shell-capable callers; a builtin would need the five dispatch wiring points (see memory `fs-new-builtin-needs-dispatch-wiring`) and is a product decision, not a missed merge |

Baseline failures unchanged and unrelated to this work (all reproduce on the
unpatched canonical tree on Windows): `tests/runtime/harnesses/test_scaffold.py`
SSE/lifespan tests (11), `tests/inner/test_goose_executor.py::test_sandbox_launch_path_wraps_active_policy`
(`.config/goose` path shape), plus the round-1 list (telemetry/tracing
collection, `tests/db/test_utils` ×4, filesystem_registry ×5, dispatch os_env
cwd, debby symlink artifact, polly params in test_chat, seatbelt/seccomp/tmux).


## Round 3 (2026-09-02, night) — the second review of the round-2 build

Same worktree and branch; code tip `3156dfa1`, canonical fast-forwarded to the
tip of this branch after the docs commit that adds this section.

| Finding | Commit | What changed |
|---|---|---|
| **P1** A stale provider-limited turn could run again after a newer user turn had already finished: the resume only checked `_active_turns` at reset time | `d74adc65` | the resume is a compare-and-swap on `_turn_bind_epoch` (captured when the wait was scheduled) plus "no active turn" plus "the captured body is still the pending one"; otherwise it steps aside and drops the body. Test reproduces waiting → newer turn → idle and asserts no second `running` |
| **P1** `trusted_commands` trusted universal executors (`python -c`, `node -e` deletion, `git restore --source=HEAD --worktree --staged .`, `git stash clear`, `docker compose down -v`, arbitrary `npx`/`make`/`tar`/`unzip`) | `3156dfa1` | structural guards in code, independent of the entry: no interpreter inline code or unpinned `-m`; runner forms (`uv run`, `npm exec`, `docker run`, …) only with the inner command pinned by the entry and judged as an argv[0]; discarding/deleting/publishing subcommands and options refused per family (git, docker, npm/pnpm/yarn, cargo, go, uv, tar, make, just); every operand and option value must stay inside the working tree (no absolute, `~`, drive or `..` path); entries naming `npx`/`uvx`/`pipx`/`bunx`, `awk`/`sed`/`perl`/…, `curl`/`wget`, a bare runner or a discarding form are rejected at load. Bundles drop `npx`, `pip install`, `corepack`, `tar`, `unzip`, `git restore`, `docker compose down`, bare `uv run`. The review corpus is pinned at ASK/DENY per bundle; the 21-command routine sample stays 0 ASK |
| **P1** ACP auto mode pre-approved any `omnigent__*` name, so a forged local tool skipped the card | `0e0c1217` | membership in `_bridge_tool_aliases` (the exact names advertised in `session/new`) via `_is_bridge_tool_call`; no snapshot → nothing is a bridge tool. Tests: forged prefix → card; no snapshot → card |
| **P2** `_pending_turn_bodies` kept every session's last body forever | `d74adc65` | a body lives only while a limit wait is pending: dropped on any other terminal end, consumed by the resume, cleared with the session's timers on `DELETE /v1/sessions/{id}` |
| **P2** F7 is process-local (timer, body, attempts die with the runner; the server may show `waiting`) | `b0bd0c60` (round 4, below) — at round 3 only documented | what holds today: a pending wait counts as active work (`_has_active_work`), so the host does not idle-reap a waiting runner; if the runner dies anyway, the session's next message re-initializes it and the crash-recovery path re-drives the unanswered turn from history (the trailing user message). Until that message the server shows `waiting`. Persisting the wait server-side is a separate change and was not started here |
| **P2** ruff red in `omnigent/runner/native/__init__.py` (I001, RUF022) | `ffe464b9` | sorted; ruff clean on every touched file |
| **P3** "0 control characters" in LANES row 298 was wrong: two bare `CR` bytes remained | `D:\Raven CLI\LANES.md` | they were `\resources` written through a non-raw string; restored to the backslash escape. Verified: bare CR 0, other control bytes 0, 572 CRLF lines |
| Canonical tree not clean | receipt | `C:\FamiliarStudio-build` carries one personal, uncommitted `.gitignore` line (`CLAUDE.local.md`) that predates the integration and is not part of it; the fast-forward does not touch `.gitignore`. Stated explicitly in the LANES receipt |

Gates for this round: see the LANES receipt (every failure reproduces on the
unpatched canonical tree; the round-2 baseline list is unchanged).


## Round 4 (2026-09-02, night) — F7 made durable across the runner process

Owner's direction while Codex reviews round 3: finish F7. What already
existed and is reused: on runner (re)connect the server re-initializes every
session bound to that runner (`omnigent/server/app.py::_on_runner_connect` →
`runner_session_initializer.initialize`), and the runner's init handler runs
crash-recovery — a history ending in an unanswered user turn is re-driven with
the `{"agent_id", "model"}` recovery body. So a limited session was never
truly stranded after a restart; it was re-driven *immediately*, into a provider
that was most likely still limited, with a fresh (unbounded across restarts)
attempt budget, and the server showed `waiting` until then.

| Piece | Commit | What changed |
|---|---|---|
| Durable record | `b0bd0c60` | `omnigent/runner/provider_limit_state.py`: one JSON file per runner data dir (`<data-dir>/runner/provider-limit-waits.json`, override `OMNIGENT_PROVIDER_LIMIT_STATE_PATH`) holding `agent_id`, `resume_at`, `attempts`, `resets_at`, `message` per waiting session. No turn body is stored (the persisted history is the source of truth). Atomic writes; unreadable or malformed content reads as "no waits" so the state file can never take a turn down |
| Runner wiring | `b0bd0c60` | a scheduled wait is recorded (attempts included) and forgotten when the resume runs or is superseded, when the turn ends for any other reason, when the budget is spent, and on `DELETE /v1/sessions/{id}`. `create_runner_app(provider_limit_state_path=…)` for tests; the runner conftest isolates every test from the real file |
| Re-init hold | `b0bd0c60` | when the server re-initializes a session that a previous process left waiting, the runner restores the attempt budget and, instead of crash-recovery re-driving the turn now, holds the session in `waiting` (status and error republished, init response says `waiting`) and schedules the resume for the remaining delay with the recovery body; a spent budget fails the session terminally instead. The same hold applies when the server re-sends init after *its* restart while this process already holds the wait |
| Server restart, runner up | `b0bd0c60` | `_catch_up_scan` (the tunnel-reconnect hook) re-asserts `waiting` with the error for every wait this process holds, so the server's rebuilt status cache does not show the session idle |

Tests: `tests/runner/test_provider_limit_state.py` (round trip, clear, atomic
write, malformed input, path resolution) and, in `tests/runner/test_runner_dispatch.py`,
the wait is persisted with its budget and cleared on delete / after the resume;
re-init holds a wait until its reset (status `waiting`, budget restored, timer,
no active turn); re-init resumes a wait whose reset has passed (waiting →
running → idle, record cleared); re-init fails a wait whose budget is spent;
`catch_up_scan` re-asserts `waiting`.

What this does not do: persist anything server-side. A runner that never comes
back leaves the server's `waiting` in place until the next message re-initializes
the session through the normal path — the same as any other runner outage.


## Round 5 (2026-09-02, night) — Codex's review of round 3

| Finding | Commit | What changed |
|---|---|---|
| **P1** `cp important.txt -t/etc` / `mv … -t/etc` were ALLOWed: the workspace check skipped short options without `=` | `83081085` | every operand and every option value — separate, `--opt=value` or attached (`-t/etc`, `-C/etc`) — must stay inside the working tree |
| **P1** destructive git forms matched by exact token only (`-Dold`, `-Mmain`, `checkout -Bmain`, `switch -C main`, `-Cmain`) | `83081085` | `_option_hits`: exact, `--opt=value`, attached short value (`-Dold`) and short clusters (`-fD`); `-B` (checkout), `-C`/`--force-create` (switch) added to the option sets |
| **P1** trusting mutable project scripts is not a boundary (`python scripts/evil.py`, `node scripts/evil.js`, `npm run wipe`, `make destroy-local-state`) | `83081085` | the server stamps the session's sandbox posture into every policy event (`context.sandbox = {"type", "confines_writes"}`, from `os_env.sandbox` via `omnigent.policies.sandbox_context`); `blast_radius` honours a trusted prefix on a project-code executor (`python`, `node`, `npm`, `pnpm`, `yarn`, `make`, `just`, `pytest`, `cargo`, `go`, `uv`, `pip`, `docker`, …) only when `confines_writes` is true (`linux_bwrap` / `darwin_seatbelt`). Structurally safe routine (git, `mkdir`/`cp`/`mv`/`touch`, `ruff`/`pyrefly`/`tsc`) needs no sandbox. Consequence, stated: every fs-lead / fs-council seat declares `sandbox: type: none`, so on them `npm test`, `pnpm build`, `python -m pytest`, `just lint`, `python scripts/gen.py`, `node tools/x.js`, `docker compose up -d` go to approval again (8 of the 21-command sample); the guardrail test derives the expectation from each bundle's declared sandbox, so enabling `linux_bwrap` on the WSL seats makes them quiet without touching the test. Residual: `git` executes its own hooks (`.git/hooks`, `core.hooksPath`) — an operator-controlled repository setting, not gated |
| **P2** WSL served the right code but `omnigent/_build_info.py` still said `06b53498` | `83081085` + deploy script | `GET /v1/info` now reports `build_commit` (the wheel-time stamp, `null` when absent); the WSL deploy script regenerates the gitignored stamp for the deployed SHA and prints the served `build_commit` |
| audit wording: "full ACP 135/0" | this doc | 135 passed in the author's Windows environment; the reviewer's environment shows 2 baseline failures (129 passed) — no round-3 regression either way |

The runner-side F7 durability (round 4) is unaffected by this round.

## Round 7 (2026-09-03) — the live dogfood test's 20 findings

Source: root session `cd9e8527` on build `1443cc88`. Seven commits, tip `aac2699d`.

| Finding | Commit | What changed |
|---|---|---|
| **P1** a late cancel of turn A killed the new turn B (ABA); orphaned turns stayed `running` forever; cancelled turns kept pending approvals | `c754601d` | cancel is a compare-and-swap on `work_id` / turn epoch (stale → no-op with `stale: true`); `reconcile_orphaned_turn` + `recover_orphaned_turn` event (status `failed`, code `orphaned_turn`); `pending_approvals.cancel_session`; the mandatory A-hangs → cancel A → B starts → late cancel A → B continues test |
| **P1** a child's emergency-stop stopped the whole tree | `c913919c` | scopes `turn` / `session` / `subtree` (default) / `root-tree` (only with `confirmed`), `dry_run`, planned ids + blast radius in the response |
| **P1** Smart Routing silently off (judge `TimeoutError`, `applied=false`) | `67a288fb` | judge health with failure classes, `GET /v1/routing/health`, `POST /v1/routing/doctor`, `OMNIGENT_ROUTING_JUDGE_TIMEOUT_S`, honest `smart_routing_enabled`, `fallback_reason` / `judge_state` in the routing receipt |
| **P2** the model catalog contradicted reality; a visual task went to a Grok seat with no image view | `d758d41f` | `omnigent/harness_task_capabilities.py`; catalog rows carry `installed/authenticated/reachable/model_available/ready/tool_capabilities`; `sys_session_send … requires=[vision]` is refused up front naming capable seats; routing drops incapable arms |
| **P2** Pi: an HTML 404 page looked like a flaky turn; a failed child's partial output was lost; a lost final answer could not be re-fetched | `86657650` | `_classify_pi_error` (config/auth → not retryable, compacted); failure receipts carry the child's last assistant text; `sys_task_result` (durable registry, `work_id` CAS, transcript fallback), auto-registered |
| **P2** wrong approval attribution; a shell grandchild hung the tool call; Claude vision hung on large images; budgets lived only in the prompt; the coordinator mutated the workspace; no supervision | `a961db03` | approvals bound to session/tool/call (cross-session verdict ignored, resolved event names the call); shell runs in its own process group and the tree is killed on timeout (+ WSL-interop `.exe` hint); `sys_os_view_image` downscales to 1568 px / 2.5 MB and reports width/height/token estimate; `runtime_budget` policy (runner stamps `turn_tool_calls` / `turn_elapsed_s`); `coordinator_only` policy (fs-lead); sub-agent watchdog (orphan sweep + one stall notice) |
| **P3** QA on a mutable artifact; numbers without provenance; infeasible constraints; disk full mid-run; skills named that do not exist | `a961db03` | `artifact_manifest` tool (create → digest, verify → `INTACT`/`VOID`); fs-lead prompt rules; `sys_session_send` disk preflight (`OMNIGENT_MIN_FREE_GIB`, default 4); skills parity test over the example bundles |

Gates: Windows-venv (.venv-win-test): runner 1899 passed / 53 failed — набор падений идентичен канону cba2d85e; server 4177 / 31 + 1 error — все baseline (posix-пути, fchmod/0o700, live-server spawn, openapi.json перегенерирован коммитом aac2699d); policies+spec+tools+runtime+entities+catalog 5316 / 33 — 31 baseline, 1 order-flake (auth_command), пин реестра builtins обновлён; inner 2494 / 70 — baseline (seatbelt/seccomp/bwrap/egress/tmux/ACP fake agent; test_loader INTERNALERROR исключён); 11 модулей не собираются без pexpect/fcntl/opentelemetry.sdk. Две настоящие регрессии раунда найдены гейтом и исправлены (двойной idle при native-interrupt — 7abb1807; выбор child'а при равном completed_at — f103a408), три пина тестов обновлены (work_id/requires/artifact_manifest).

Deploy: канон ff → aac2699d, десктоп пересобран и зазеркален (exe 33F3B679…, smoke: health ok, /v1/info.build_commit = aac2699d, UI 200, стор создан; бэкап D:\FS-build-backup-20260902\backend-pre-allwork-20260903-175858); WSL: клон 1443cc88→aac2699d, штамп, venv sync, web-бандл, tmux fs-server, /v1/info.build_commit = aac2699d, smart_routing_enabled true, alembic zf4a5b6c7d8e без изменений, бэкап chat.db; отсоединённый wsl.exe без консоли зависал — выкат выполнен через shell-пайп.

Assumptions to verify in the next dogfood: `coordinator_only` in `examples/fs-lead/config.yaml`
gates the root seat only (children run under their own bundle specs); the
`stalled` inbox notice is delivered through the same `sub_agent` item path as
terminal results, so a parent that never drains its inbox never sees it.

### Round 7b (2026-09-03) — the remaining items

| Item | Commit | What changed |
|---|---|---|
| `coordinator_only` would have denied the workers too: a bundle's guardrails govern every session under its agent id | `7c052cd2` | the engine stamps `context.conversation = {id, root_id, is_root}` into every policy event; the policy applies to the root only (`root_only`, default true) |
| budgets were per turn and needed the runner gate's stamp | `7c052cd2` | `runtime_budget` counts tool calls and the task clock itself via `state_updates` (`runtime_budget.tool_calls` / `.started_at` in `session_state`); `max_tool_calls` / `max_wall_seconds` hold across the session; fs-council uses them |
| the frozen review set was enforced only by the prompt | `7c052cd2` | `sys_session_send … args.artifact_manifest` is re-verified at dispatch: `VOID` refuses with the file lists, `INTACT` stamps the digest into the child's input |
| MCP elicitation approvals carried no binding | `7c052cd2` | bound as `tool_name="mcp_elicitation"` |
| the live routing judge timed out at 9 s | WSL launch env | `OMNIGENT_ROUTING_JUDGE_TIMEOUT_S=30` in `fs-server-launch.py` (the server `llm:` is a free-tier OpenRouter model); doctor after restart: после рестарта с OMNIGENT_ROUTING_JUDGE_TIMEOUT_S=30 доктор даёт status ok, latency 21 с (модель llm: openrouter nemotron-3-ultra free; до этого судья падал по таймауту 9 с) |

Gates: policies+runtime/policies+tools+spec+runner dispatch/approvals/gate+openapi+bundles+pi: 4413 passed / 5 baseline (polly ×2, debby symlink, load_skill ×2); целевые тесты нового кода 193/0. Deploy: канон ff → 7c052cd2; десктоп пересобран и зазеркален (exe 65A837F5…, smoke: health ok, /v1/info.build_commit = 7c052cd2, UI 200; бэкап backend-pre-allwork-20260903-190319); WSL: клон aac2699d→7c052cd2, штамп, venv sync, web-бандл, tmux, /v1/info.build_commit = 7c052cd2, alembic zf4a5b6c7d8e без изменений, бэкап chat.db.

