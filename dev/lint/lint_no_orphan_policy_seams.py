"""Flag policy observation seams that nothing in production calls.

What goes wrong
---------------

A policy phase is only enforced where some production code builds the
evaluation and asks the engine for a verdict. Such a site is a *seam*.
A seam with no caller is a control that cannot fire — and it is worse
than no control at all, because the code reads as if the phase were
covered: the class has the method, the method has a docstring, the tests
are green, and nothing anywhere runs it.

That is not hypothetical. ``RunnerToolPolicyGate.evaluate_tool_result``
(``omnigent/runner/policy.py``) builds a full ``TOOL_RESULT`` evaluation,
handles ALLOW / DENY / ASK, is documented as "the prior gate contract",
and has exactly two callers in the repository — its own unit test and a
test for a different policy. The runner constructs the gate
(``omnigent/runner/app.py``) and calls only ``evaluate_tool_call``. So
every locally dispatched builtin tool — ``sys_os_shell`` included —
returns its output to the model without the ``TOOL_RESULT`` phase ever
running.

What this catches
-----------------

A function or method in ``omnigent/`` that

1. builds a policy evaluation — it constructs an ``EvaluationContext``
   with a ``phase=`` keyword, or names one of the ``PHASE_*`` wire
   strings; and
2. is never *referenced* by name anywhere else in ``omnigent/``.

Reference, not call, is the right test, and the first draft of this
lint got it wrong: matching calls alone reported three seams that are
perfectly reachable — ``CopilotExecutor._on_permission_request`` and
``PiExecutor._gate_native_tool`` are handed to their servers as
callbacks (``on_permission_request=self._on_permission_request``,
``self._tool_server._policy_gate = self._gate_native_tool``), and
``generate_background_title`` is imported under an alias. A seam is
reached if anything mentions it: a call, an attribute access, a bare
name, or an import.

Matching is by bare name across the whole package, so a seam invoked
through any binding of that name counts as reached. That is
deliberately generous: the check would rather miss an orphan than
invent one, and every hit it does report is a name that appears
nowhere in ``omnigent/`` except its own definition.

Known orphans live in ``dev/lint/orphan_policy_seams_baseline.txt``, one
``path::qualname`` per line with a trailing ``# reason``. The baseline
is checked in both directions: a new orphan fails the lint, and so does
a baseline entry that has since acquired a caller — a stale allowance
is how a frozen list quietly stops describing the code.

This is not the same check as ``lint_no_orphan_kernels.py``, which asks
whether a governance kernel is attached to anything. This one asks
whether the attachment point itself is ever reached.

Exit code 1 if any unlisted orphan is found, or if the baseline is stale.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

# Wire strings for the policy phases. A function naming one of these is
# building or routing a policy evaluation.
_PHASE_WIRE_STRINGS = frozenset(
    {
        "PHASE_REQUEST",
        "PHASE_RESPONSE",
        "PHASE_TOOL_CALL",
        "PHASE_TOOL_RESULT",
        "PHASE_LLM_REQUEST",
        "PHASE_LLM_RESPONSE",
    },
)

# Constructor whose ``phase=`` keyword marks an evaluation being built.
_EVALUATION_CONTEXT = "EvaluationContext"

# Baseline file, resolved relative to this script so the lint runs the
# same way from a hook, from CI, and from a shell in any directory.
_BASELINE_PATH = Path(__file__).with_name("orphan_policy_seams_baseline.txt")


class _SeamCollector(ast.NodeVisitor):
    """
    Collect seam definitions and called names from one module.

    :param module: Repo-relative module path, e.g.
        ``"omnigent/runner/policy.py"``.
    """

    def __init__(self, module: str) -> None:
        self.module = module
        self.seams: list[tuple[str, int]] = []
        self.referenced_names: set[str] = set()
        self._scope: list[str] = []

    # ── definitions ────────────────────────────────────────────────

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Record the function and recurse with its name on the scope."""
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Record the async function and recurse with its name on the scope."""
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Recurse with the class name on the scope so qualnames are full."""
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """
        Record *node* as a seam when its body builds an evaluation.

        :param node: The function definition being visited.
        """
        if _builds_an_evaluation(node):
            qualname = ".".join([*self._scope, node.name])
            self.seams.append((qualname, node.lineno))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    # ── references ─────────────────────────────────────────────────

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Record ``x.name`` — a call, a callback handed off, either way reached."""
        self.referenced_names.add(node.attr)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        """Record a bare ``name`` reference."""
        self.referenced_names.add(node.id)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Record imported names, including ones bound under an alias."""
        for alias in node.names:
            self.referenced_names.add(alias.name)
        self.generic_visit(node)


def _called_name(func: ast.expr) -> str | None:
    """
    Return the bare name being called, if there is one.

    :param func: The ``func`` node of a :class:`ast.Call`.
    :returns: ``"evaluate_tool_result"`` for both ``gate.evaluate_tool_result(...)``
        and a bare ``evaluate_tool_result(...)``; ``None`` for calls
        whose target is not a plain name or attribute.
    """
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _builds_an_evaluation(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """
    Whether *node*'s own body builds or routes a policy evaluation.

    Nested function definitions are skipped: a closure that builds the
    evaluation is its own seam, and attributing it to the enclosing
    function would hide an orphan behind a reachable parent.

    :param node: The function definition to inspect.
    :returns: ``True`` when the body constructs an
        :class:`EvaluationContext` with a phase, or names a ``PHASE_*``
        wire string.
    """
    for child in _own_body_nodes(node):
        if isinstance(child, ast.Call):
            called = _called_name(child.func)
            if called == _EVALUATION_CONTEXT and any(
                keyword.arg == "phase" for keyword in child.keywords
            ):
                return True
        if isinstance(child, ast.Constant) and child.value in _PHASE_WIRE_STRINGS:
            return True
    return False


def _own_body_nodes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """
    Walk *node*'s body, not descending into nested function definitions.

    :param node: The function whose own statements are wanted.
    :returns: Every node belonging to this function directly.
    """
    collected: list[ast.AST] = []
    stack: list[ast.AST] = list(node.body)
    while stack:
        current = stack.pop()
        collected.append(current)
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return collected


def scan(paths: list[Path], root: Path) -> list[tuple[str, str, int]]:
    """
    Find seams with no in-package caller.

    :param paths: Python files to scan.
    :param root: Repository root, used to render relative paths.
    :returns: ``(relative_path, qualname, lineno)`` for each orphan,
        sorted.
    """
    seams: list[tuple[str, str, int]] = []
    referenced: set[str] = set()

    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            # A file we cannot parse is not evidence of a clean tree;
            # say so rather than skipping silently.
            sys.stdout.write(f"{path}: could not be parsed; lint result is incomplete\n")
            continue
        relative = path.relative_to(root).as_posix()
        collector = _SeamCollector(relative)
        collector.visit(tree)
        referenced |= collector.referenced_names
        seams.extend((relative, qualname, lineno) for qualname, lineno in collector.seams)

    return sorted(
        (relative, qualname, lineno)
        for relative, qualname, lineno in seams
        if qualname.rsplit(".", 1)[-1] not in referenced
    )


def load_baseline(path: Path) -> set[str]:
    """
    Read the allowed-orphan baseline.

    :param path: Baseline file path.
    :returns: Set of ``"relative/path.py::qualname"`` keys. Empty when
        the file is absent.
    """
    if not path.is_file():
        return set()
    entries: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            entries.add(line)
    return entries


def main(argv: list[str]) -> int:
    """
    Scan the package and compare orphans against the baseline.

    File arguments are accepted and **ignored** on purpose, so the
    script can be wired as a ``pre-commit`` hook without care about
    ``pass_filenames``. Reachability is a whole-package question: given
    only the changed files, every seam whose caller lives elsewhere
    would be reported as an orphan. A lint that invents findings when
    invoked the ordinary way does not survive contact with a hook, so
    the scan is always the full ``omnigent/`` tree.

    :param argv: Command-line args. Any file arguments are ignored.
    :returns: Exit code — 0 clean, 1 on a new orphan or a stale
        baseline entry.
    """
    del argv
    root = Path(__file__).resolve().parents[2]
    paths = sorted((root / "omnigent").rglob("*.py"))

    orphans = scan(paths, root)
    found = {f"{relative}::{qualname}" for relative, qualname, _ in orphans}
    baseline = load_baseline(_BASELINE_PATH)

    new_orphans = [entry for entry in orphans if f"{entry[0]}::{entry[1]}" not in baseline]
    stale = sorted(baseline - found)

    if new_orphans:
        for relative, qualname, lineno in new_orphans:
            sys.stdout.write(
                f"{relative}:{lineno}: policy seam {qualname!r} has no caller in omnigent/ — "
                "the phase it evaluates cannot fire\n",
            )
        sys.stdout.write(
            "\nA policy seam nothing calls is a control that cannot run, while the "
            "code reads as though the phase were covered. Either wire it up at the "
            "site that produces the event, or add it to "
            f"{_BASELINE_PATH.name} with the reason it is unreachable on purpose.\n",
        )

    if stale:
        for entry in stale:
            sys.stdout.write(
                f"{entry}: listed in {_BASELINE_PATH.name} but it now has a caller — "
                "remove the line\n",
            )
        sys.stdout.write(
            "\nA baseline that outlives the hole it described stops being a record "
            "of known debt and becomes a blanket exemption.\n",
        )

    return 1 if (new_orphans or stale) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
