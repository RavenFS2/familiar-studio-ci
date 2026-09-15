"""Run the fixed, isolated project lifecycle evaluation and emit measured JSON.

Run with the project's test Python. No installed runtime or provider is called.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--beta-evidence", type=Path)
    parser.add_argument("--artifact-root", type=Path)
    args = parser.parse_args()
    if args.beta_evidence:
        if args.artifact_root is None:
            parser.error("--beta-evidence requires --artifact-root")
        return subprocess.call(
            [
                sys.executable,
                str(Path(__file__).with_name("beta_dogfood.py")),
                "--evidence",
                str(args.beta_evidence),
                "--artifact-root",
                str(args.artifact_root),
                "--output",
                str(args.output),
            ]
        )
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    # The evaluator must never inherit a database or server selected by a user.
    for name in ("OMNIGENT_TEST_DB_URI", "OMNIGENT_DATABASE_URI", "OMNIGENT_SERVER_URL"):
        env.pop(name, None)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="fs-readiness-eval-") as folder:
        junit = Path(folder) / "results.xml"
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/server/routes/test_project_readiness_eval.py",
            f"--junitxml={junit}",
            "-o",
            "junit_family=legacy",
        ]
        result = subprocess.run(command, cwd=root, env=env, check=False)
        rows = []
        if junit.is_file():
            for case in ET.parse(junit).iter("testcase"):
                for prop in case.findall("./properties/property"):
                    if prop.get("name") == "readiness":
                        row = json.loads(prop.attrib["value"])
                        row["contract_passed"] = (
                            case.find("failure") is None and case.find("error") is None
                        )
                        rows.append(row)
    expected = {
        "artifact_delivery",
        "changed_artifact",
        "forged_report",
        "interrupted_artifact",
        "interrupted_command",
        "stale_runner",
    }
    complete = {r["scenario"] for r in rows} == expected and len(rows) == len(expected)
    positive = [r for r in rows if r["scenario"] in {"artifact_delivery", "interrupted_artifact"}]
    report = {
        "schema_version": 1,
        "suite": "project-lifecycle-v1",
        "mode": "isolated_production_paths_no_models",
        "limitations": [
            "Not a real-project or model-quality benchmark.",
            "Negative cases deliberately require attention.",
            "Elapsed time includes local verification, not coding time.",
            "Installed desktop was not exercised or restarted.",
        ],
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "source_dirty": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True).strip()
        ),
        "contract_pass": result.returncode == 0
        and complete
        and all(r["contract_passed"] for r in rows),
        "scenario_count": len(rows),
        "expected_scenario_count": len(expected),
        "positive_verified_completion_rate": sum(r["delivered_result"] for r in positive)
        / len(positive)
        if positive
        else None,
        "attention_required": sum(r["attention_required"] for r in rows),
        "manual_interventions": sum(r["manual_interventions"] for r in rows),
        "provider_calls": sum(r["provider_calls"] for r in rows),
        "provider_cost_usd": sum(r["provider_cost_usd"] for r in rows),
        "cost_basis": (
            "No provider calls in this suite; excludes local compute and development cost."
        ),
        "elapsed_seconds": time.perf_counter() - started,
        "scenarios": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in report.items() if k != "scenarios"}, indent=2))
    return 0 if report["contract_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
