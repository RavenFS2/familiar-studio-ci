import json
import subprocess
import sys
from pathlib import Path


def test_cli_collects_real_failed_artifact_and_keeps_other_slots(tmp_path):
    root = tmp_path / "cli-trial"
    checkout = Path(__file__).parents[2]

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "qa.productivity", *map(str, args)],
            cwd=checkout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )

    created = cli(
        "prepare",
        root,
        "--repetitions",
        1,
        "--environment",
        "authored-fixture",
        "--budget-seconds",
        60,
    )
    assert created.returncode == 0, created.stderr
    assert len(json.loads(created.stdout)["slots"]) == 6
    assert cli("begin", root, "money-r1-control").returncode == 0
    finished = cli("finish", root, "money-r1-control", "--outcome", "completed")
    assert finished.returncode == 1, finished.stderr
    receipt = json.loads(finished.stdout)
    assert receipt["outcome"] == "acceptance_failed"
    assert receipt["evidence_scope"] == "local_functional_diagnostic"
    duplicate = cli("finish", root, "money-r1-control", "--outcome", "completed")
    assert duplicate.returncode == 2
    result = cli("report", root)
    assert result.returncode == 0
    assert json.loads(result.stdout)["missing"] == 5
