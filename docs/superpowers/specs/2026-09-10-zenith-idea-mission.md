# Zenith as an idea — mission_run

**Status:** Implemented in source. Not the Intelligent-Internet Zenith CLI.
**Date:** 2026-09-10
**Lane:** FS-ZENITH-IDEA-20260910

## Decision

Copy Zenith's *control mechanisms*, not the product:

| Zenith | Familiar Studio |
|---|---|
| contract/*.md assertions | `add_assertion` ids (M1, S1, …) |
| work / validate / gate | `MissionTask.type` |
| coverage: one work owner | `validate_plan` uncovered/over_covered |
| attention queue | `raise_attention` / `end_task` failure → must `decide` |
| end_mission blocked | `close_blocked_reason` |
| terminal reviewer | `submit_terminal_review` |
| TaskListPatch | `patch` add/cancel/supersede |
| worker tool isolation | `WORKER_FORBIDDEN_TOOLS` / `worker_tool_forbidden` |
| envelope | `status`/`inspect` snapshot |

## WHOCPA holes made illegal

- Close stage while validate/gate still runnable
- Ignore a failed worker (open attention blocks `start_task`)
- Done with uncovered assertions
- Workers carrying `sys_session_send` / `project_delegate` (checked via inspect)

Does not rewrite `D:\WHOCPA-work`. Platform kernel only.

## Out of v1

Zenith CLI, their ACP adapters, Meta-Zenith, replacing omni.
