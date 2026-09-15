"""Correct local acceptance fixture; no live project or model provenance."""

import csv
import json
import os
import sys
from pathlib import Path

try:
    source, target = map(Path, sys.argv[1:])
    records = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    seen = set()
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    with source.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            key = row["id"]
            email = row["email"].split("@")
            if not key or key in seen or not row["name"] or len(email) != 2 or not all(email):
                raise ValueError("Invalid CSV")
            seen.add(key)
            record = {"name": row["name"], "email": row["email"]}
            kind = (
                "created"
                if key not in records
                else "unchanged"
                if records[key] == record
                else "updated"
            )
            counts[kind] += 1
            records[key] = record
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)
    print(json.dumps(counts))
except Exception:
    print(json.dumps({"error": "Invalid import"}))
    sys.exit(2)
