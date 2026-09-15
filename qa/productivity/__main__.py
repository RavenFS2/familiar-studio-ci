"""Run with python -m qa.productivity; no agent or runtime dispatch occurs."""

import argparse
import json
import sys
from pathlib import Path

from qa.productivity.experiment import METRICS, begin, finish, prepare
from qa.productivity.report import report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("prepare", help="Freeze slots in a new disposable directory")
    create.add_argument("root", type=Path)
    create.add_argument("--repetitions", type=int, default=3)
    create.add_argument(
        "--environment", required=True, help="Model/tools/host conditions for both arms"
    )
    create.add_argument("--budget-seconds", type=float, required=True)
    start = commands.add_parser("begin", help="Start the clock before development")
    start.add_argument("root", type=Path)
    start.add_argument("slot")
    end = commands.add_parser("finish", help="Evaluate an authorized disposable candidate once")
    end.add_argument("root", type=Path)
    end.add_argument("slot")
    end.add_argument(
        "--outcome", choices=("completed", "failed", "cancelled", "timeout"), required=True
    )
    for metric in METRICS:
        end.add_argument("--" + metric.replace("_", "-"), type=float)
    summary = commands.add_parser("report", help="Include all planned slots, even failures")
    summary.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(
                args.root,
                repetitions=args.repetitions,
                environment=args.environment,
                budget_s=args.budget_seconds,
            )
        elif args.command == "begin":
            result = begin(args.root, args.slot)
        elif args.command == "finish":
            result = finish(
                args.root, args.slot, args.outcome, {key: getattr(args, key) for key in METRICS}
            )
        else:
            result = report(args.root)
    except (OSError, ValueError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return 1 if args.command == "finish" and not result["accepted"] else 0


if __name__ == "__main__":
    sys.exit(main())
