# Daily GitHub AI-trends research pipeline — slice 1 + fix slice

Date: 2026-08-30. Lane: FS-LEARN-RESEARCH-01. Status: slice 1 implemented,
then hardened by the fix slice after adversarial review.

## Fix-slice changes (supersede details below where they conflict)

- Runner dispatch branch added — the tool was advertised but
  unreachable at runtime in slice 1.
- `fetch_trending` returns `TrendingScan(findings, warnings)`: a
  failing keyword becomes a warning with partial results kept; raises
  only when every keyword failed. Shared monotonic deadline
  (`deadline_seconds`, default 120 s) clamps per-request timeouts.
- Query carries `archived:false`; `days` bounded 1..3650; malformed
  200-responses and null star counts degrade instead of raising; the
  tool boundary never leaks exceptions (catch-all → `ERROR:` string).
- Bool-excluding bounded-int validation via the shared
  `parse_bounded_int` helper; keyword count capped at 8; token
  resolution reuses the Copilot `GITHUB_TOKEN_ENV_VARS` convention;
  onboarding catalog lists the tool.



## Goal

Every day, automatically: scan GitHub for new/popular AI work, have an
LLM agent evaluate what matters for this platform, produce a report
with explicit verdicts, and route integrate-candidates to a human
decision. The recurrence, run history, budgets, and UI come from the
existing scheduled-tasks subsystem — this slice adds only the data
source, the tool, and the agent.

## Components

1. **`omnigent/research/github_trending.py`** — deterministic
   trending approximation over the GitHub REST search API (no HTML
   scraping): repos *created* in a recent window, above a star floor,
   matching AI keywords, one search per keyword, merged/deduped
   (keeping all matched keywords), ranked by stars. Anonymous works
   (10 req/min covers a daily scan); `GH_TOKEN`/`GITHUB_TOKEN` raises
   the limit. Injectable transport + injectable `today` for hermetic
   tests. Typed failures (`GithubSearchError`) with an actionable
   rate-limit message.
2. **`github_trending` builtin**
   (`omnigent/tools/builtins/github_trending.py`) — user-enablable via
   `tools.builtins`; returns JSON findings (stars, topics, license,
   dates, matched keywords). Token precedence: spec config `token` →
   env.
3. **`examples/fs-research`** — the research agent. Prompt encodes:
   scan → dedupe against `reports/seen.json` → 5-criteria rubric
   (relevance to orchestration/memory/harnesses/sandboxing/verify
   loops; maturity; license; integration cost; novelty vs existing
   subsystems; 0–10) → verdict `INTEGRATE_CANDIDATE` (>=7) / `WATCH` /
   `SKIP` → dated report `reports/YYYY-MM-DD.md` with expanded
   rationale for candidates → lessons into its own curated memory
   (dogfoods the learning loop). Verdicts are explicitly
   recommendations; integration decisions stay with a human.
4. **Scheduling** — a `ScheduledTask` bound to the registered agent
   with `FREQ=DAILY` (see the example README; creation is a runtime
   mutation and is done by the operator, not by this change).

## Consciously accepted limits

- "Trending" here = new repos that got stars fast. True star-velocity
  of *old* repos needs star-history snapshots — a slice-2 candidate
  (persist daily scan results and diff).
- No DB entity for findings/decisions in slice 1 (file-based report +
  seen-log). A `research_finding` entity/store/routes + review UI page
  is slice 2, pending shared-path ownership (FS-CLOUD-WORKFLOW-01).

## Gates run (2026-08-30, Windows, non-elevated, .venv-win-test)

- `tests/research/test_github_trending.py` +
  `tests/tools/builtins/test_github_trending_tool.py` — part of the
  lane's **57 passed** focused run.
- Ruff check + format clean; Pyrefly (scoped, venv interpreter)
  **0 errors**.
