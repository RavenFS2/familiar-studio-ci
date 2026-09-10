#!/usr/bin/env python3
"""Offline regression test: E2E UI Required must not need judge config for
non-web PRs.

`check.sh` case 1 already exits PASS the moment it sees the PR touches no
`web/**` files, before it ever looks at `E2E_UI_JUDGE_MODEL`,
`OPENAI_BASE_URL`, or `OPENAI_API_KEY`. But the workflow step that invokes
it (`e2e-ui-required.yml`, job `require-e2e-ui`) used to hard-require
`OMNIGENT_CI_E2E_JUDGE_MODEL` with `: "${E2E_UI_JUDGE_MODEL:?...}"` *before*
calling the script at all -- so a repo that has not configured the judge
model/gateway secrets fails this required check on every PR, including PRs
that never touch `web/**` and have nothing for the judge to evaluate.

This test executes the ACTUAL `run:` shell extracted from the workflow YAML
(not a paraphrase of it) against a stubbed `gh`, so it exercises exactly
what CI runs:

  * no-web PR, judge model/gateway unset -> must exit 0 (the bug: used to
    exit 1 on the premature `:?` guard).
  * web-touching PR, judge model unset -> must still exit non-zero
    (fail-closed is preserved for PRs that actually need the judge).
"""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
WORKFLOW_YML = REPO_ROOT / ".github" / "workflows" / "e2e-ui-required.yml"
JOB_NAME = "require-e2e-ui"
STEP_NAME = "Require e2e_ui coverage or effective waiver"

GH_STUB = """#!/usr/bin/env bash
# Minimal offline stub of `gh` for this regression test only. Emits the
# canned `status<TAB>filename` lines from FAKE_GH_FILES_TSV for any
# `gh api .../pulls/*/files ...` call and refuses anything else so the
# test fails loudly if the script under test starts reaching further than
# expected (e.g. into the LLM judge or label/review calls).
set -euo pipefail
if [[ "${1:-}" == "api" ]]; then
  echo "${FAKE_GH_FILES_TSV:-}"
  exit 0
fi
echo "unstubbed gh invocation in test: $*" >&2
exit 99
"""


def _extract_run_step() -> str:
    with WORKFLOW_YML.open() as fh:
        doc = yaml.safe_load(fh)
    job = doc["jobs"][JOB_NAME]
    for step in job["steps"]:
        if step.get("name") == STEP_NAME:
            return step["run"]
    raise AssertionError(f"step {STEP_NAME!r} not found in job {JOB_NAME!r}")


class E2eUiRequiredNoWebEarlyExitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bin_dir = pathlib.Path(self.tmp.name)
        gh_stub_path = bin_dir / "gh"
        gh_stub_path.write_text(GH_STUB)
        gh_stub_path.chmod(gh_stub_path.stat().st_mode | stat.S_IEXEC)

        run_script_path = bin_dir / "run-step.sh"
        run_script_path.write_text(_extract_run_step())
        run_script_path.chmod(run_script_path.stat().st_mode | stat.S_IEXEC)
        self.run_script_path = run_script_path

        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "test-token",
            "REPO": "RavenFS2/familiar-studio-platform",
            "PR": "999",
            "MAINTAINERS": "",
            # Deliberately absent: OPENAI_BASE_URL, OPENAI_API_KEY,
            # E2E_UI_JUDGE_MODEL -- the exact "not configured" state this
            # test exists to cover.
        }

    def _run(self, files_tsv: str) -> subprocess.CompletedProcess:
        env = dict(self.env)
        env["FAKE_GH_FILES_TSV"] = files_tsv
        return subprocess.run(
            ["bash", str(self.run_script_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_non_web_pr_passes_without_judge_model_or_gateway_secrets(self) -> None:
        result = self._run("M\tREADME.md\nA\tdocs/notes.md\n")
        self.assertEqual(
            result.returncode,
            0,
            "a PR touching no web/** files must pass E2E UI Required "
            "without OMNIGENT_CI_E2E_JUDGE_MODEL or gateway secrets "
            f"configured.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )

    def test_web_touching_pr_still_fails_closed_without_judge_model(self) -> None:
        result = self._run("M\tweb/src/App.tsx\n")
        self.assertNotEqual(
            result.returncode,
            0,
            "a PR that DOES touch web/** must still fail closed when "
            "OMNIGENT_CI_E2E_JUDGE_MODEL is not configured -- the fix "
            "for the non-web case must not weaken this gate",
        )


if __name__ == "__main__":
    unittest.main()
