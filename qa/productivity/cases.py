"""Public project briefs and fixed starting artifacts for diagnostic runs."""

from pathlib import Path

CASES = {
    "money": "money.md",
    "import": "import.md",
    "web": "web.md",
}


def seed(case: str, workspace: Path) -> None:
    source = Path(__file__).parent / "corpus"
    (workspace / "TASK.md").write_bytes((source / CASES[case]).read_bytes())
    if case == "money":
        (workspace / "money.py").write_bytes((source / "money_seed.txt").read_bytes())
