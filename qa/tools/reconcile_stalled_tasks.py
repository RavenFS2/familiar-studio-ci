"""Operator API-only reconciliation. Review the saved preview before applying it."""

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    body = {"dry_run": not args.apply}
    if args.apply:
        body["expected"] = json.loads(args.preview.read_text(encoding="utf-8"))["data"]
    request = Request(
        "http://127.0.0.1:16767/v1/tasks/reconciliation",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=60) as response:
        result = json.load(response)
    output = args.preview.with_suffix(".applied.json") if args.apply else args.preview
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {"dry_run": not args.apply, "count": len(result["data"]), "output": str(output)}
        )
    )


if __name__ == "__main__":
    main()
