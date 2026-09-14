#!/usr/bin/env bash
# Printed on every attach. Deliberately short: the two things you came here to
# do, and the one number that decides how long you can keep doing them.
set -euo pipefail

cat <<'BANNER'

Familiar Studio — cloud dev environment

  Run the suite            uv run pytest tests -m "not databricks" -n auto
  Run one area             uv run pytest tests/cloud_execution -q
  Serve the platform       uv run omnigent server --host 0.0.0.0 --port 16777 --no-open
                           (port 16777 is forwarded; open it from the Ports tab)

  Free Codespaces quota is 120 core-hours a month on a personal account, so a
  2-core machine buys about 60 hours. Stop the Codespace when you step away --
  it bills by the hour it is running, not by what it is doing.

  The full test matrix also runs for free and without any hour cap on the
  public CI mirror; see deploy/mirror-ci/README.md. Prefer that for whole-suite
  runs and keep this box for work that needs a shell.

BANNER
