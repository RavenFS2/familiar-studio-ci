# Antigravity Auto Mode and Pi Turn Stability Plan

**Goal:** Make headless Antigravity workers autonomous by default and prevent Pi from overlapping runner turns before the resident TUI reports a real terminal status.

## Antigravity

1. Change the launch-argument regression test so an absent `permission_mode` expects `--dangerously-skip-permissions`, while explicit non-bypass modes remain prompt-preserving.
2. Run the focused test and observe RED.
3. Make `antigravity-native` use the headless auto default with an explicit opt-out.
4. Run the focused test to GREEN.

## Pi

1. Add a runner regression proving that Pi's transport completion does not release its active turn and that a second message buffers until `external_session_status: idle`.
2. Run the focused test and observe RED.
3. Keep the Pi runner slot until the extension's terminal edge, then release it and drain exactly one buffered continuation.
4. Run the focused test to GREEN.

## Verification

Run both focused files, adjacent Pi executor/extension tests, formatter/linter checks for changed files, and inspect the final diff. Do not install, restart, merge, push, or touch the running Omnigent copy.
