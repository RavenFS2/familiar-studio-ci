"""Tests for the hot-file growth ratchet."""

from __future__ import annotations

from pathlib import Path

import pytest

from dev.lint import lint_no_hot_file_growth as hook


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sizes: dict[str, int]) -> Path:
    """Materialise files of the given line counts and chdir into the tree."""
    for relative, lines in sizes.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n" * lines, encoding="utf-8")
    (tmp_path / "dev" / "lint").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_files_at_their_ceiling_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, monkeypatch, {"omnigent/hot.py": 10})
    hook.BASELINE_PATH.write_text("omnigent/hot.py 10\n", encoding="utf-8")
    assert hook.check(hook.read_baseline()) == []
    assert hook.main([]) == 0


def test_growth_past_the_ceiling_fails_and_names_the_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, monkeypatch, {"omnigent/hot.py": 13})
    hook.BASELINE_PATH.write_text("omnigent/hot.py 10  # frozen\n", encoding="utf-8")
    assert hook.main([]) == 1
    err = capsys.readouterr().err
    assert "omnigent/hot.py: 13 lines, ceiling 10 (+3)" in err
    assert "own module" in err


def test_a_shrunk_file_fails_until_the_ceiling_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ratchet only moves down, and it must be moved — silence would let it grow back."""
    _repo(tmp_path, monkeypatch, {"omnigent/hot.py": 7})
    hook.BASELINE_PATH.write_text("omnigent/hot.py 10\n", encoding="utf-8")
    problems = hook.check(hook.read_baseline())
    assert len(problems) == 1
    assert "shrank" in problems[0]

    assert hook.main(["--write-baseline"]) == 0
    assert hook.read_baseline() == {"omnigent/hot.py": 7}
    assert hook.main([]) == 0


def test_a_missing_listed_file_is_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, monkeypatch, {})
    hook.BASELINE_PATH.write_text("omnigent/gone.py 3\n", encoding="utf-8")
    assert hook.check(hook.read_baseline()) == [
        "omnigent/gone.py: listed in the baseline but missing"
    ]


def test_the_real_baseline_holds_on_the_real_tree() -> None:
    """The hook is only worth having if the checked-in tree passes it."""
    repo_root = Path(__file__).resolve().parents[3]
    baseline = hook.read_baseline(repo_root / hook.BASELINE_PATH)
    assert baseline, "the hot-file baseline is empty"
    problems: list[str] = []
    for file_path, ceiling in baseline.items():
        actual = hook._count_lines(repo_root / file_path)
        if actual != ceiling:
            problems.append(f"{file_path}: {actual} != {ceiling}")
    assert problems == []
