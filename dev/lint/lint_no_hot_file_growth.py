"""Ratchet the size of the repository's hot files.

Six modules hold most of the fork's runtime and grow fastest exactly where an
upstream merge hurts most: between 2026-09-01 and 2026-09-09
``omnigent/runner/app.py`` grew by 2 067 lines to 12 991 and
``omnigent/runner/tool_dispatch.py`` by 1 419 to 9 976. Every one of those
lines will be re-resolved against upstream at the next merge.

This hook freezes each listed file at the line count recorded in
``dev/lint/hot_file_size_baseline.txt`` and fails when a file grows past it.
New behaviour goes into a new module with a call site in the hot file — the
shape ``omnigent/runner/acceptance_execution.py`` and ``wave_gate.py`` took —
and a shrink is recorded by rewriting the baseline (``--write-baseline``), so
the ceiling only ever moves down. A deliberate exception is a one-line edit
to the baseline in the same change, reviewed as such.

The baseline is a ratchet, not a permission slip: a listed file that shrank
below its ceiling fails too, so the ceiling follows the file down.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASELINE_PATH = Path("dev/lint/hot_file_size_baseline.txt")

#: Lines of slack tolerated above the ceiling before the hook fails. Zero:
#: a call site for a new module costs a handful of lines and must be paid
#: for by removing as many, or by lowering the baseline honestly.
SLACK_LINES = 0


def _count_lines(path: Path) -> int:
    with path.open("rb") as handle:
        return sum(1 for _ in handle)


def read_baseline(path: Path = BASELINE_PATH) -> dict[str, int]:
    """
    :param path: The baseline file.
    :returns: Mapping of repository-relative file path to its line ceiling.
    """
    entries: dict[str, int] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        file_path, _, ceiling = line.rpartition(" ")
        entries[file_path.strip()] = int(ceiling)
    return entries


def write_baseline(files: list[str], path: Path = BASELINE_PATH) -> None:
    """Record the current line count of every listed file as its ceiling.

    :param files: Repository-relative paths to freeze.
    :param path: Where to write.
    """
    header = (
        "# Hot-file line ceilings. lint_no_hot_file_growth.py fails when a file\n"
        "# grows past its number or shrinks below it without this file following.\n"
        "# Lower a number by shrinking the file; raise one only in a reviewed change\n"
        "# that says why the growth could not live in a new module.\n"
    )
    body = "".join(f"{file_path} {_count_lines(Path(file_path))}\n" for file_path in sorted(files))
    path.write_text(header + body, encoding="utf-8")


def check(baseline: dict[str, int]) -> list[str]:
    """
    :param baseline: File → ceiling.
    :returns: One message per violation; empty when every file is within its ceiling.
    """
    problems: list[str] = []
    for file_path, ceiling in baseline.items():
        path = Path(file_path)
        if not path.exists():
            problems.append(f"{file_path}: listed in the baseline but missing")
            continue
        actual = _count_lines(path)
        if actual > ceiling + SLACK_LINES:
            problems.append(
                f"{file_path}: {actual} lines, ceiling {ceiling} (+{actual - ceiling}). "
                "Put the new behaviour in its own module and call it from here."
            )
        elif actual < ceiling:
            problems.append(
                f"{file_path}: {actual} lines, ceiling {ceiling} — it shrank; "
                "lower the ceiling with `--write-baseline` so it cannot grow back."
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="rewrite the baseline from the current line counts of the listed files",
    )
    args = parser.parse_args(argv)
    if not BASELINE_PATH.exists():
        print(f"{BASELINE_PATH} is missing", file=sys.stderr)
        return 2
    baseline = read_baseline()
    if args.write_baseline:
        write_baseline(list(baseline))
        print(f"baseline rewritten for {len(baseline)} file(s)")
        return 0
    problems = check(baseline)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "\nA hot file grew. Every line added here is re-resolved at the next upstream "
            "merge; new behaviour belongs in a new module with one call site in the hot file.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
