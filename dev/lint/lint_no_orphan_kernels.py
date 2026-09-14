"""Reject new modules that no runtime entry point can ever reach.

A kernel nobody calls is documentation, not behaviour: it passes unit tests,
reports green gates and changes nothing at runtime. This hook walks the import
graph of ``omnigent/`` from the real entry points (``[project.scripts]``,
``__main__``, modules runnable as ``python -m``, alembic migrations) and flags
any module that is reachable only from tests -- or from nowhere at all.

Three rules keep the answer honest. A package ``__init__`` that only re-exports
its submodules does not keep them alive: the re-export is how a caller would
reach a kernel, not proof that one did. A module whose only importer is a test
is an orphan, however green that test is. And a ``__main__`` guard is a claim
to be an entry point, not evidence of one -- a kernel and the CLI wrapping it
can sit on the same unreachable island and vouch for each other, so a guarded
module counts as a root only once code that already runs spawns it.

Existing orphans are frozen in ``orphan_kernels_baseline.txt``. The baseline is
a ratchet: a new orphan fails, and an entry that stopped being an orphan fails
too, so wiring a kernel up forces the list to shrink.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import tomllib

PACKAGE = "omnigent"
BASELINE_PATH = Path("dev/lint/orphan_kernels_baseline.txt")

#: A bare dotted path, so a docstring sentence never counts as a reference.
DOTTED_PATH_RE = re.compile(r"[A-Za-z_][\w.]*")

#: Alembic imports revision modules by path at runtime, never by name.
DYNAMIC_ROOT_PREFIXES = ("omnigent.db.migrations",)

#: Modules executed directly rather than imported by a caller.
EXECUTED_MODULES = (f"{PACKAGE}.__main__",)

#: A parse of the real tree can only shrink so far before the walk itself is
#: broken; a hook that scans nothing must fail loudly instead of passing.
MIN_MODULES = 400


@dataclass(frozen=True)
class Graph:
    """Import graph of the package under analysis."""

    modules: dict[str, Path]
    edges: dict[str, frozenset[str]]
    roots: frozenset[str]


def _module_name(package_root: Path, path: Path) -> str:
    """Return the dotted module name of *path* inside *package_root*."""
    relative = path.relative_to(package_root.parent).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def collect_modules(package_root: Path) -> dict[str, Path]:
    """Return every importable module under *package_root* by dotted name."""
    modules: dict[str, Path] = {}
    for path in sorted(package_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        modules[_module_name(package_root, path)] = path
    return modules


def _resolve(candidate: str, modules: dict[str, Path]) -> str | None:
    """Return the longest known module prefix of a dotted *candidate*."""
    parts = candidate.split(".")
    while parts:
        name = ".".join(parts)
        if name in modules:
            return name
        parts.pop()
    return None


def _absolute_target(module: str, is_package: bool, node: ast.ImportFrom) -> str:
    """Return the absolute module a relative ``from ... import`` points at."""
    parts = module.split(".")
    base = parts if is_package else parts[:-1]
    if node.level > 1:
        base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _imported_names(module: str, path: Path, node: ast.AST) -> list[str]:
    """Return the dotted targets one import statement refers to."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    if node.level:
        target = _absolute_target(module, path.name == "__init__.py", node)
    else:
        target = node.module or ""
    return [target, *(f"{target}.{alias.name}" for alias in node.names)]


def _referenced_names(value: str) -> list[str]:
    """Return dotted module candidates named by a string literal.

    Registries address a module three ways: as a dotted path
    (``"omnigent.policies.builtins.safety.ask_on_os_tools"``), as
    ``module:attribute`` (``"omnigent.runner.background_titles.sdk:generate"``)
    and as a file path (``"omnigent/inner/hook_scripts/claude_router_hook.py"``).
    Prose that merely mentions a module is not a reference.
    """
    if value.startswith(f"{PACKAGE}/") and value.endswith(".py"):
        return [value[: -len(".py")].replace("/", ".")]
    if not value.startswith(f"{PACKAGE}."):
        return []
    candidate = value.split(":", 1)[0]
    return [candidate] if DOTTED_PATH_RE.fullmatch(candidate) else []


def _has_main_guard(tree: ast.Module) -> bool:
    """Return whether the module runs itself under ``python -m``."""
    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and any(
                isinstance(comparator, ast.Constant) and comparator.value == "__main__"
                for comparator in test.comparators
            )
        ):
            return True
    return False


def _parse(path: Path) -> ast.Module | None:
    """Return the parsed module at *path*, or ``None`` when it cannot be read."""
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _is_pure_facade(tree: ast.Module) -> bool:
    """Return whether a package ``__init__`` only re-exports its submodules.

    A facade holds a docstring, imports and ``__all__`` and nothing else. Once
    it defines behaviour of its own, importing it is a real use of the package.
    """
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if all(
                isinstance(target, ast.Name) and target.id.startswith("__") for target in targets
            ):
                continue
        return False
    return True


def _reexports(
    module: str, path: Path, tree: ast.Module, modules: dict[str, Path]
) -> dict[str, str]:
    """Return the ``name -> submodule`` map a facade ``__init__`` publishes."""
    if path.name != "__init__.py" or not _is_pure_facade(tree):
        return {}
    exported: set[str] | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            values = getattr(node.value, "elts", [])
            exported = {
                element.value
                for element in values
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            }
    published: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        target = _absolute_target(module, True, node) if node.level else (node.module or "")
        submodule = _resolve(target, modules)
        if submodule is None or not submodule.startswith(f"{module}."):
            continue
        for alias in node.names:
            name = alias.asname or alias.name
            if exported is None or name in exported:
                published[name] = submodule
    return published


def _docstring_nodes(tree: ast.Module) -> set[int]:
    """Return the ids of every Constant node that is a docstring.

    Prose does not spawn a process. A module named only in documentation is
    documented, not called, so its docstring must not vouch for it.
    """
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            found.add(id(body[0].value))
    return found


def _spawn_literals(tree: ast.Module) -> list[str]:
    """Return every non-docstring string literal in *tree*.

    Includes the constant parts of f-strings, because a command line is
    usually built as ``f"{python} -m omnigent.some.worker"`` and the dotted
    name survives only in the literal fragment.
    """
    skip = _docstring_nodes(tree)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        if isinstance(node.value, str)
        if id(node) not in skip
    ]


def _spawn_callers(
    guarded: Iterable[str],
    modules: Mapping[str, Path],
    trees: Mapping[str, ast.Module | None],
) -> dict[str, set[str]]:
    """Return, per guarded module, the modules whose code names it.

    A caller spawns a guarded module three ways, none of which is an import:
    ``-m`` with the dotted name (often inside an f-string, where only the
    literal fragment survives), the module's file name handed to
    ``Path(__file__).parent / ...``, or a full script path. All three are
    string literals in real code, so that is what this looks for.

    A bare file name is ambiguous when two guarded modules share it, so it
    counts only when the name is unique or when one of them sits in the
    calling module's own package -- which is exactly where
    ``Path(__file__).parent`` points.
    """
    callers: dict[str, set[str]] = {module: set() for module in guarded}
    owners: dict[str, list[str]] = {}
    for module in callers:
        if module in modules:
            owners.setdefault(modules[module].name, []).append(module)

    def _named_by(literal: str, module: str, source: str) -> bool:
        if module in literal:
            return True
        path = modules.get(module)
        if path is None:
            return False
        basename = path.name
        if literal != basename and not literal.endswith(("/" + basename, "\\" + basename)):
            return False
        sharing = owners.get(basename, [])
        if len(sharing) == 1:
            return True
        package = source.rsplit(".", 1)[0]
        return module.rsplit(".", 1)[0] == package

    for source, tree in trees.items():
        if tree is None:
            continue
        literals = _spawn_literals(tree)
        if not literals:
            continue
        for module, names in callers.items():
            if source == module:
                continue
            if any(_named_by(literal, module, source) for literal in literals):
                names.add(source)
    return callers


def build_graph(package_root: Path, entry_points: frozenset[str]) -> Graph:
    """Return the import graph of *package_root* rooted at *entry_points*."""
    modules = collect_modules(package_root)
    trees = {module: _parse(path) for module, path in modules.items()}
    facades = {
        module: published
        for module, path in modules.items()
        if (tree := trees[module]) is not None
        if (published := _reexports(module, path, tree, modules))
    }

    edges: dict[str, frozenset[str]] = {}
    for module, path in modules.items():
        tree = trees[module]
        if tree is None:
            edges[module] = frozenset()
            continue
        targets: set[str] = set()
        # A facade's own re-exports do not keep a submodule alive: they are how
        # callers reach it, not evidence that anyone did.
        facade_names = facades.get(module, {})
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                candidates = _referenced_names(node.value)
            else:
                candidates = _imported_names(module, path, node)
            if isinstance(node, ast.ImportFrom):
                package = _resolve(
                    _absolute_target(module, path.name == "__init__.py", node)
                    if node.level
                    else (node.module or ""),
                    modules,
                )
                published = facades.get(package or "", {})
                targets.update(
                    published[alias.name] for alias in node.names if alias.name in published
                )
            for candidate in candidates:
                resolved = _resolve(candidate, modules)
                if resolved is None or resolved == module:
                    continue
                if facade_names and resolved.startswith(f"{module}."):
                    continue
                targets.add(resolved)
        # Importing a module executes every package above it, so reaching a
        # child reaches its parents; the reverse is not true.
        parent = module.rsplit(".", 1)[0]
        if parent != module and parent in modules:
            targets.add(parent)
        edges[module] = frozenset(targets)

    roots = {name for name in entry_points if name in modules}
    roots.update(name for name in EXECUTED_MODULES if name in modules)
    roots.update(name for name in modules if name.startswith(DYNAMIC_ROOT_PREFIXES))

    # A ``__main__`` guard is a claim to be a root, not evidence of one. A
    # kernel and the CLI that wraps it can sit on the same unreachable island
    # and vouch for each other: the CLI declares itself runnable, the kernel
    # rides in on its imports, and nothing that actually runs calls either. A
    # guarded module joins the roots only once code already on the graph names
    # it -- the spawn a caller writes as a dotted string, a ``-m`` argument or
    # a script path. Prose in a docstring or a Markdown skill is not a caller.
    guarded = {
        module for module, tree in trees.items() if tree is not None and _has_main_guard(tree)
    }
    callers = _spawn_callers(guarded, modules, trees)
    while True:
        live = _walk(roots, edges)
        promoted = {
            module
            for module in guarded - roots
            if callers.get(module, set()) & live or any(module in edges[c] for c in live)
        }
        if not promoted:
            break
        roots |= promoted
    return Graph(modules=modules, edges=edges, roots=frozenset(roots))


def _walk(roots: Iterable[str], edges: Mapping[str, frozenset[str]]) -> frozenset[str]:
    """Return every module reachable from *roots* along *edges*."""
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        pending.extend(edges.get(module, frozenset()) - seen)
    return frozenset(seen)


def reachable(graph: Graph) -> frozenset[str]:
    """Return every module reachable from the graph's roots."""
    return _walk(graph.roots, graph.edges)


def read_entry_points(pyproject: Path) -> frozenset[str]:
    """Return the modules named by packaging entry points."""
    try:
        config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return frozenset()
    project = config.get("project", {})
    targets: list[str] = list(project.get("scripts", {}).values())
    for group in project.get("entry-points", {}).values():
        targets.extend(group.values())
    return frozenset(target.split(":", 1)[0] for target in targets)


def find_orphans(repo_root: Path) -> list[str]:
    """Return the modules no runtime entry point reaches, sorted by name."""
    package_root = repo_root / PACKAGE
    entry_points = read_entry_points(repo_root / "pyproject.toml")
    graph = build_graph(package_root, entry_points)
    if not graph.roots:
        raise RuntimeError(
            f"no runtime entry points resolved under {package_root}; "
            "the reachability walk would call every module an orphan"
        )
    return sorted(set(graph.modules) - reachable(graph))


def load_baseline(path: Path) -> list[str]:
    """Return the frozen orphan list, ignoring comments and blank lines."""
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [
        stripped for line in lines if (stripped := line.strip()) if not stripped.startswith("#")
    ]


def _repo_root() -> Path:
    """Return the repository root, preferring git over the current directory."""
    try:
        output = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True)
    except (OSError, subprocess.CalledProcessError):
        return Path.cwd()
    return Path(output.strip())


def main() -> int:
    """Compare the live orphan set against the baseline ratchet."""
    repo_root = _repo_root()
    package_root = repo_root / PACKAGE
    if not package_root.is_dir():
        sys.stdout.write(f"{PACKAGE}/ not found under {repo_root}\n")
        return 1

    module_count = len(collect_modules(package_root))
    if module_count < MIN_MODULES:
        sys.stdout.write(
            f"only {module_count} modules parsed under {package_root} "
            f"(expected at least {MIN_MODULES}); the scan is broken, not clean\n"
        )
        return 1

    orphans = find_orphans(repo_root)
    baseline = load_baseline(repo_root / BASELINE_PATH)
    added = sorted(set(orphans) - set(baseline))
    removed = sorted(set(baseline) - set(orphans))
    if not added and not removed:
        return 0

    for module in added:
        sys.stdout.write(
            f"{module}: unreachable from every runtime entry point; "
            "no import path and no registry reference outside tests\n"
        )
    for module in removed:
        sys.stdout.write(
            f"{module}: listed in {BASELINE_PATH.as_posix()} but no longer an "
            "orphan; drop the line so the ratchet keeps its meaning\n"
        )
    if added:
        sys.stdout.write(
            "\nA kernel with no caller is a contract, not behaviour. Wire the new "
            "module into a path that actually runs (CLI command, server route, "
            "runner dispatch, registry entry) in the same change.\n"
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
