"""Compare independently collected matched runs; emit a reviewable experimental report.

Usage: python -m qa.adaptive_delivery.benchmark runs.json --output comparison.json
The report is evidence analysis, never authorization to promote a default policy.
"""

import argparse
import json
from pathlib import Path

from qa.adaptive_delivery.analysis import compare_matched_runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = json.loads(args.runs.read_text(encoding="utf-8"))
    report = compare_matched_runs(source["pairs"], scalar_margin=source.get("scalar_margin", 0))
    report["boundary"] = (
        "Imported evidence requires exact Task/check/artifact review; "
        "no scheduling default was changed."
    )
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
