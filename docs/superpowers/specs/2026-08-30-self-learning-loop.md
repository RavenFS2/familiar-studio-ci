# Self-learning loop (Hermes-style agent memory) — slice 1 + fix slice

Date: 2026-08-30. Lane: FS-LEARN-RESEARCH-01. Status: slice 1 implemented,
then re-architected by the fix slice after an 8-angle adversarial review
returned CHANGES REQUIRED (10 confirmed findings).

## Fix-slice architecture (supersedes the "Slice 1" description below)

- **Stable memory home.** Memory lives in
  `~/.omnigent/agent_memory/<sanitized-spec-name>/` (override:
  `OMNIGENT_AGENT_MEMORY_DIR`), not in the agent image: every launch
  flow bundles the agent and executes from a disposable version-keyed
  extraction dir, so image-local writes died on any version bump. The
  image's `memory/` files seed a fresh home once. Requires `name:`;
  same name = shared memory (documented contract).
- **Injection at the documented seam.** The parser no longer touches
  `instructions` — `AgentSpec.memory: MemoryConfig | None` is pure
  data, and `build_instructions` (runtime/prompt.py) renders the
  snapshot fresh each build via `memory_framework_instructions()`,
  after all user-authored parts and before lifecycle framework text.
  Bonus: the snapshot is now live per session even for cached specs.
- **Runner dispatch wired.** `_MEMORY_TOOLS`/`_RESEARCH_TOOLS` sets,
  `_ALL_LOCAL_TOOLS` + `_NATIVE_RELAY_BUILTIN_TOOLS` membership, and
  `execute_tool` branches (`_execute_memory_tool`,
  `_execute_github_trending_tool`) — the slice-1 tools were advertised
  but unreachable at runtime.
- **Single owner.** `omnigent/runtime/agent_memory.py` owns home
  resolution, seeding, rendering, sanitization, and the cross-process
  lock; `spec/memory.py` keeps only `MemoryConfig` + discovery.
- **Hardening.** Injection defense (delimiter lines neutralized on
  render + rejected on write + untrusted-data framing); strict-UTF-8
  read on the write path (no mojibake write-back); fsync before the
  atomic replace; lockfile serializes read-modify-write;
  shrink-over-cap mutations allowed so an over-filled file is
  recoverable; bounded reads on render.



## Goal

Make platform agents learn across sessions the way Nous Research's
Hermes agent does: a closed loop of (1) small, hard-capped,
agent-curated memory always in context, (2) a write tool with cap
overflow surfaced as an error, (3) a background review that turns
recent conversations into memory entries and skill drafts, and
(4) full-text recall over past sessions.

## What already existed (reused, not rebuilt)

- **Skills**: `SkillSpec` + `skills/<dir>/SKILL.md` discovery
  (`omnigent/spec/parser.py`), harness-aware distribution — the
  procedural-memory half of Hermes is native here.
- **Recall**: the `search_conversations` builtin (FTS over all
  conversations) — Hermes' `session_search` equivalent.
- **Scheduling**: the scheduled-tasks subsystem fires an agent session
  on an RRULE — carries the periodic reflection.
- **Hindsight builtins** (`hindsight_retain/recall/reflect`) — the
  optional SaaS alternative; unchanged.

## Slice 1 (this change)

1. **`omnigent/spec/memory.py`** — memory discovery + snapshot
   rendering. An agent image opts in by having a `memory/` directory
   next to `config.yaml` (presence-based, like `skills/`):
   - `memory/MEMORY.md` — agent facts/lessons, default cap 4000 chars;
   - `memory/USER.md` — user profile, default cap 2000 chars
     (rendered only when non-empty).
   The optional top-level `memory:` block tunes `max_chars` /
   `user_max_chars` or disables with `memory: false`.
2. **Parser injection** (`omnigent/spec/parser.py`): the rendered
   snapshot (usage headers + content + loop hint) is appended AFTER
   user-authored instructions at parse time — a frozen snapshot,
   flowing to every harness through the existing instructions path.
   Oversized/hand-broken files truncate with a marker instead of
   failing the parse; the cap is strict only on the write path.
3. **`memory_manage` builtin**
   (`omnigent/tools/builtins/memory_manage.py`): actions
   `add`/`replace`/`remove` on `memory`/`user` targets; atomic
   same-directory replace; over-cap mutations rejected with current
   usage. Framework-registered by
   `ToolManager._register_memory_tools` when `spec.memory_dir` is set;
   the name is reserved in the builtin registry so specs can't shadow
   it.
4. **`examples/fs-reflector`** — the background review as an agent:
   scheduled periodically, it searches recent conversations of a
   target agent (`params.target_agent_dir`), writes consolidated
   memory entries, and proposes skills as drafts under
   `skills/_proposed/<name>/SKILL.md`. The `_proposed` directory is
   the write-approval gate: a human moves a draft into `skills/<name>/`
   to activate it.

## Consciously accepted semantics

- **Frozen snapshot, next-session visibility** — same as Hermes and
  same as self-authored skills today. For agents cached from bundles
  (`AgentCache` caches parsed specs in memory per agent_id), a memory
  edit reaches the prompt only after a bundle refresh/eviction —
  identical to the existing behavior for self-authored skills, so no
  new surprise. Directory-run agents (`omnigent run <dir>`) re-parse
  per run.
- **No DB entity in slice 1** — memory lives in the agent image like
  skills do. A DB-backed memory store (per-workspace, API-exposed,
  UI-visible) is slice 2 and requires shared-path ownership currently
  held by FS-CLOUD-WORKFLOW-01 (`server/app.py`, migrations).

## Slice 2 candidates (not implemented)

- Post-turn automatic reflection (true Hermes background review) —
  needs a hook after response completion; the runner paths that could
  host it are lane-frozen today.
- Memory/skills write-approval UI; DB-backed memory with history.
- `session_search` scoping by agent for cheaper reflector queries.

## Gates run (2026-08-30, Windows, non-elevated, .venv-win-test)

- Focused pytest: `tests/spec/test_memory.py`,
  `tests/tools/builtins/test_memory_manage.py`,
  `tests/tools/test_manager_memory.py` + research tests +
  `test_registry_unified.py` — **57 passed**.
- Surrounding regression `tests/spec/test_parser.py` +
  `tests/tools/test_manager.py`: 13 failures, **bit-identical on the
  clean base SHA `09789577`** (host-skills leakage from
  `~/.claude/skills` + documented Windows non-utf8/host-walk reds) —
  environmental, not lane-caused.
- Ruff check + format: clean on all lane files.
- Pyrefly (scoped, venv interpreter): **0 errors**.
