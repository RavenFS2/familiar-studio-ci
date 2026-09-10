"""Tests for the no-orphan-kernels hook."""

from __future__ import annotations

from pathlib import Path

import pytest

from dev.lint import lint_no_orphan_kernels
from dev.lint.lint_no_orphan_kernels import (
    BASELINE_PATH,
    find_orphans,
    load_baseline,
    main,
    read_entry_points,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

ENTRY_POINT_PYPROJECT = (
    '[project]\nname = "omnigent"\n\n[project.scripts]\nomnigent = "omnigent.cli:main"\n'
)


def _tree(root: Path, modules: dict[str, str], pyproject: str | None = None) -> Path:
    """Materialise a synthetic ``omnigent`` package under *root*."""
    package = root / "omnigent"
    for relative, body in modules.items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        ENTRY_POINT_PYPROJECT if pyproject is None else pyproject,
        encoding="utf-8",
    )
    return root


def test_entry_point_and_its_imports_are_reachable(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "from omnigent.engine import run\n",
            "engine.py": "def run() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_module_only_tests_import_is_an_orphan(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "kernel.py": "def evaluate() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.kernel"]


def test_dotted_registry_literal_keeps_a_module_reachable(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": 'HANDLERS = ("omnigent.policies.deny.on_shell",)\n',
            "policies/__init__.py": "",
            "policies/deny.py": "def on_shell() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_module_attribute_literal_keeps_a_module_reachable(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": 'SPEC = "omnigent.titles.sdk:generate"\n',
            "titles/__init__.py": "",
            "titles/sdk.py": "def generate() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_prose_mentioning_a_module_is_not_a_reference(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": '"""See omnigent.kernel for the evaluator contract."""\n',
            "kernel.py": "def evaluate() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.kernel"]


def test_file_path_literal_keeps_a_hook_script_reachable(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": 'HOOK = "omnigent/hooks/router.py"\n',
            "hooks/__init__.py": "",
            "hooks/router.py": "def hook() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_relative_imports_are_followed(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "from omnigent.pkg import entry\n",
            "pkg/__init__.py": "from .entry import start\n",
            "pkg/entry.py": "from ..shared import helper\n\n\ndef start() -> None:\n    pass\n",
            "shared.py": "def helper() -> None:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_alembic_revisions_are_roots(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "db/__init__.py": "",
            "db/migrations/__init__.py": "",
            "db/migrations/versions/__init__.py": "",
            "db/migrations/versions/a1_add_table.py": "from omnigent.schema import table\n",
            "schema.py": "table = object()\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_entry_point_groups_are_roots(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "plugin.py": "def register() -> None:\n    pass\n",
        },
        pyproject=(
            '[project]\nname = "omnigent"\n\n'
            '[project.scripts]\nomnigent = "omnigent.cli:main"\n\n'
            '[project.entry-points."omnigent.harness"]\nlocal = "omnigent.plugin:register"\n'
        ),
    )

    assert find_orphans(tmp_path) == []


GUARDED_HOOK = 'def run() -> None:\n    pass\n\n\nif __name__ == "__main__":\n    run()\n'


def test_module_spawned_by_dotted_name_is_a_root(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": 'CMD = "python -m omnigent.hook"\n\n\ndef main() -> None:\n    pass\n',
            "hook.py": GUARDED_HOOK,
        },
    )

    assert find_orphans(tmp_path) == []


def test_module_spawned_from_an_fstring_is_a_root(tmp_path: Path) -> None:
    """A command line built with an f-string keeps only a literal fragment."""
    _tree(
        tmp_path,
        {
            "cli.py": (
                'def main(python: str) -> str:\n    return f"{python} -I -m omnigent.hook"\n'
            ),
            "hook.py": GUARDED_HOOK,
        },
    )

    assert find_orphans(tmp_path) == []


def test_module_spawned_by_its_file_name_is_a_root(tmp_path: Path) -> None:
    """``Path(__file__).parent / "hook.py"`` names a file, never a module."""
    _tree(
        tmp_path,
        {
            "cli.py": (
                "from pathlib import Path\n\n"
                'SCRIPT = str(Path(__file__).parent / "hook.py")\n\n\n'
                "def main() -> None:\n    pass\n"
            ),
            "hook.py": GUARDED_HOOK,
        },
    )

    assert find_orphans(tmp_path) == []


def test_a_guarded_module_nobody_spawns_is_an_orphan(tmp_path: Path) -> None:
    """The loophole: declaring yourself runnable is not being run."""
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "hook.py": GUARDED_HOOK,
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.hook"]


def test_a_kernel_reached_only_by_an_unspawned_cli_is_an_orphan(tmp_path: Path) -> None:
    """The governance shape: a pure kernel and the CLI that wraps it.

    The CLI declares itself runnable and imports the kernel, so from inside
    the island both look reachable. Nothing that runs names either one.
    """
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "kernel.py": "def evaluate() -> bool:\n    return True\n",
            "checker.py": (
                "from omnigent.kernel import evaluate\n\n\n"
                "def main() -> int:\n    return 0 if evaluate() else 1\n\n\n"
                'if __name__ == "__main__":\n    raise SystemExit(main())\n'
            ),
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.checker", "omnigent.kernel"]


def test_a_docstring_naming_a_module_does_not_spawn_it(tmp_path: Path) -> None:
    """Prose describing ``python -m ...`` is documentation, not a caller."""
    _tree(
        tmp_path,
        {
            "cli.py": (
                '"""Run it with python -m omnigent.hook."""\n\n\ndef main() -> None:\n    pass\n'
            ),
            "hook.py": GUARDED_HOOK,
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.hook"]


def test_two_guarded_modules_sharing_a_file_name_stay_apart(tmp_path: Path) -> None:
    """A bare file name reaches the caller's own package, not its namesake."""
    _tree(
        tmp_path,
        {
            "tools/__init__.py": "",
            "tools/local.py": (
                'from pathlib import Path\n\nRUNNER = str(Path(__file__).parent / "_runner.py")\n'
            ),
            "tools/_runner.py": GUARDED_HOOK,
            "harnesses/__init__.py": "",
            "harnesses/_runner.py": GUARDED_HOOK,
            "cli.py": (
                "from omnigent.tools import local\n\n\ndef main() -> None:\n    del local\n"
            ),
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.harnesses", "omnigent.harnesses._runner"]


def test_facade_reexport_alone_does_not_keep_a_submodule_alive(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "pkg/__init__.py": (
                '"""Facade."""\n\nfrom omnigent.pkg.kernel import Kernel\n\n__all__ = ["Kernel"]\n'
            ),
            "pkg/kernel.py": "class Kernel:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == ["omnigent.pkg", "omnigent.pkg.kernel"]


def test_importing_a_reexported_name_reaches_the_submodule(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "from omnigent.pkg import Kernel\n",
            "pkg/__init__.py": (
                '"""Facade."""\n\nfrom omnigent.pkg.kernel import Kernel\n\n__all__ = ["Kernel"]\n'
            ),
            "pkg/kernel.py": "class Kernel:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_a_package_init_with_behaviour_is_not_a_facade(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "cli.py": "import omnigent.pkg\n",
            "pkg/__init__.py": (
                "from omnigent.pkg.kernel import Kernel\n\n\n"
                "def build() -> Kernel:\n    return Kernel()\n"
            ),
            "pkg/kernel.py": "class Kernel:\n    pass\n",
        },
    )

    assert find_orphans(tmp_path) == []


def test_a_tree_without_entry_points_is_refused(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {"kernel.py": "def evaluate() -> None:\n    pass\n"},
        pyproject='[project]\nname = "omnigent"\n',
    )

    with pytest.raises(RuntimeError, match="no runtime entry points"):
        find_orphans(tmp_path)


def test_read_entry_points_survives_a_broken_pyproject(tmp_path: Path) -> None:
    broken = tmp_path / "pyproject.toml"
    broken.write_text("[project\n", encoding="utf-8")

    assert read_entry_points(broken) == frozenset()


def test_load_baseline_ignores_comments_and_blank_lines(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("# frozen\n\nomnigent.kernel\n  omnigent.other  \n", encoding="utf-8")

    assert load_baseline(baseline) == ["omnigent.kernel", "omnigent.other"]


def _small_repo(tmp_path: Path, baseline: str) -> Path:
    """Return a synthetic repo whose only orphan is ``omnigent.kernel``."""
    _tree(
        tmp_path,
        {
            "cli.py": "def main() -> None:\n    pass\n",
            "kernel.py": "def evaluate() -> None:\n    pass\n",
        },
    )
    path = tmp_path / BASELINE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(baseline, encoding="utf-8")
    return tmp_path


def test_main_accepts_an_orphan_that_is_already_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _small_repo(tmp_path, "omnigent.kernel\n")
    monkeypatch.setattr(lint_no_orphan_kernels, "_repo_root", lambda: repo)
    monkeypatch.setattr(lint_no_orphan_kernels, "MIN_MODULES", 1)

    assert main() == 0


def test_main_flags_a_new_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _small_repo(tmp_path, "# nothing frozen yet\n")
    monkeypatch.setattr(lint_no_orphan_kernels, "_repo_root", lambda: repo)
    monkeypatch.setattr(lint_no_orphan_kernels, "MIN_MODULES", 1)

    assert main() == 1
    output = capsys.readouterr().out
    assert "omnigent.kernel: unreachable from every runtime entry point" in output
    assert "A kernel with no caller is a contract" in output


def test_main_flags_a_baseline_entry_that_stopped_being_an_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _small_repo(tmp_path, "omnigent.kernel\nomnigent.cli\n")
    monkeypatch.setattr(lint_no_orphan_kernels, "_repo_root", lambda: repo)
    monkeypatch.setattr(lint_no_orphan_kernels, "MIN_MODULES", 1)

    assert main() == 1
    assert "drop the line so the ratchet keeps its meaning" in capsys.readouterr().out


def test_main_refuses_a_scan_that_parsed_almost_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _small_repo(tmp_path, "omnigent.kernel\n")
    monkeypatch.setattr(lint_no_orphan_kernels, "_repo_root", lambda: repo)

    assert main() == 1
    assert "the scan is broken, not clean" in capsys.readouterr().out


def test_main_refuses_a_tree_without_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(lint_no_orphan_kernels, "_repo_root", lambda: tmp_path)

    assert main() == 1
    assert "omnigent/ not found" in capsys.readouterr().out


def test_repository_baseline_matches_the_live_orphan_set() -> None:
    """The shipped ratchet must describe the tree it ships with.

    Compared as sets: the file groups its entries so a reader can see which
    orphans are an open gap and which are deliberate, and that grouping is
    not alphabetical.
    """
    assert set(find_orphans(REPO_ROOT)) == set(load_baseline(REPO_ROOT / BASELINE_PATH))


def test_the_governance_kernels_stay_on_the_execution_path() -> None:
    """Guard the wiring, so losing it again is loud rather than quiet.

    These five decide task tier, council composition, debate legitimacy and
    stage advancement. They spent their first life reachable only by a chair
    choosing to type ``python -m omnigent.orchestration.checker``; they are
    on the write path now, through
    ``policies.builtins.startup_governance``. If one drops back into the
    baseline, this is what says so.
    """
    orphans = set(find_orphans(REPO_ROOT))
    assert not orphans & {
        "omnigent.orchestration.checker",
        "omnigent.orchestration.startup_chain",
        "omnigent.orchestration.startup_protocol",
        "omnigent.orchestration.task_fingerprint",
        "omnigent.orchestration.team_blueprint",
    }
