"""Validate complete JUnit release reports against exact, expiring exclusions."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

REQUIRED = {
    "test_id",
    "platform",
    "classification",
    "fingerprint",
    "owner",
    "introduced_before",
    "disposition",
    "expires",
    "evidence",
}
CLASSES = {"product_bug", "dependency_gap", "platform_contract", "external_flake"}


def validate(
    failures: dict[str, str], baseline: list[dict], platform: str, today: str
) -> list[str]:
    errors = []
    entries = {}
    for record in baseline:
        if (
            not isinstance(record, dict)
            or not record.keys() >= REQUIRED
            or any(
                not isinstance(record.get(key), str) or not record[key].strip() for key in REQUIRED
            )
        ):
            errors.append("invalid baseline entry")
            continue
        if record["platform"] != platform:
            continue
        key = record["test_id"]
        if key in entries:
            errors.append(f"duplicate: {key}")
        entries[key] = record
        if record["classification"] not in CLASSES:
            errors.append(f"invalid classification: {key}")
        if (
            record["classification"] not in {"external_flake", "platform_contract"}
            or record["disposition"] != "temporary"
        ):
            errors.append(f"blocking defect: {key}")
        try:
            if date.fromisoformat(record["expires"]) <= date.fromisoformat(today):
                errors.append(f"expired: {key}")
        except ValueError:
            errors.append(f"invalid expiry: {key}")
        if key not in failures:
            errors.append(f"obsolete or missing coverage: {key}")
    for key, fingerprint in failures.items():
        if key not in entries:
            errors.append(f"unclassified: {key}")
        elif fingerprint != entries[key]["fingerprint"]:
            errors.append(f"changed fingerprint: {key}")
    return errors


def read_reports(paths: list[Path]) -> dict[str, str]:
    failures = {}
    count = 0
    for path in paths:
        root = ET.parse(path).getroot()
        cases = list(root.iter("testcase"))
        if not cases:
            raise ValueError(f"No test cases: {path}")
        count += len(cases)
        for case in cases:
            errors = [child for child in case if child.tag in {"failure", "error"}]
            if errors:
                key = f"{case.get('classname', '')}.{case.get('name', '')}"
                content = "\n".join(
                    f"{e.tag}:{e.get('type', '')}:{e.get('message', '')}:{e.text or ''}"
                    for e in errors
                )
                fingerprint = hashlib.sha256(content.encode()).hexdigest()
                if key in failures and failures[key] != fingerprint:
                    raise ValueError(f"Conflicting failure reports: {key}")
                failures[key] = fingerprint
    if count == 0:
        raise ValueError("No release coverage supplied")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path)
    parser.add_argument("--platform", required=True)
    parser.add_argument(
        "--baseline",
        type=Path,
        default=Path(__file__).parents[1] / "baselines/release_failures.json",
    )
    args = parser.parse_args()
    try:
        failures = read_reports(args.reports)
        errors = validate(
            failures,
            json.loads(args.baseline.read_text(encoding="utf-8")),
            args.platform,
            datetime.now(UTC).date().isoformat(),
        )
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"Invalid release evidence: {exc}")
        return 1
    print("\n".join(errors) if errors else "release baseline: PASS")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
