---
name: zenith-mission
description: >-
  Run a long product mission with Zenith-as-idea mission_run: assertions,
  work/validate/gate, blocking attention, refuse to close early. Use for
  WHOCPA-class projects. Not the Zenith CLI.
---

# Mission (Zenith as an idea)

If `mission_run` is missing from the schema, report `MISSION_RUN_UNAVAILABLE`.

## Protocol

1. `start` + `add_assertion` for every requirement id (M1, S2, H4, …).
2. `submit_plan` with work + validate + gate. Every assertion has exactly
   one work owner. Validate/work tasks need a `skill`.
3. `start_task` only while attention is empty and the task is runnable.
4. Failed worker or `request_attention` → drain `decide` before anything else.
5. `end_mission` only after all tasks terminal, assertions passed, and
   `submit_terminal_review done=true`.
6. Never give workers `sys_session_send`, `project_delegate`, or `mission_run`.
   Check with `inspect` + `tool_name`.
