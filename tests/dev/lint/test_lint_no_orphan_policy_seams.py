"""Tests for the orphan-policy-seam lint.

Two kinds of test here, and the second kind is the one that earns its
keep. The synthetic cases pin the rule; the live case runs the lint over
the real ``omnigent/`` tree and pins the exact orphan it finds, so the
lint cannot quietly go from "reports the known hole" to "reports
nothing" — the failure mode of every baseline-backed check.

The false-positive cases are not hypothetical: the first draft matched
calls only and flagged three reachable seams — two callbacks handed off
by reference and one function imported under an alias. Each is pinned
below so the generosity of the reference rule cannot be narrowed by
accident.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_LINT_DIR = Path(__file__).resolve().parents[3] / "dev" / "lint"
sys.path.insert(0, str(_LINT_DIR))

from lint_no_orphan_policy_seams import (  # noqa: E402 - path shim above
    _BASELINE_PATH,
    load_baseline,
    main,
    scan,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _write(tmp_path: Path, name: str, source: str) -> Path:
    """
    Write *source* to *name* under *tmp_path*.

    :param tmp_path: Pytest temp directory, used as the scan root.
    :param name: File name to create.
    :param source: Python source text.
    :returns: The written path.
    """
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


# ── the rule ────────────────────────────────────────────────────────────────


def test_a_seam_nobody_mentions_is_an_orphan(tmp_path: Path) -> None:
    """A phase evaluation with no reference anywhere is reported."""
    path = _write(
        tmp_path,
        "gate.py",
        "class Gate:\n"
        "    async def evaluate_result(self, output):\n"
        "        ctx = EvaluationContext(phase=Phase.TOOL_RESULT, content=output)\n"
        "        return ctx\n",
    )

    assert scan([path], tmp_path) == [("gate.py", "Gate.evaluate_result", 2)]


def test_a_seam_that_is_called_is_not_an_orphan(tmp_path: Path) -> None:
    """The ordinary case: something calls it."""
    path = _write(
        tmp_path,
        "gate.py",
        "class Gate:\n"
        "    async def evaluate_result(self, output):\n"
        "        return EvaluationContext(phase=Phase.TOOL_RESULT, content=output)\n"
        "\n"
        "async def run(gate, output):\n"
        "    return await gate.evaluate_result(output)\n",
    )

    assert scan([path], tmp_path) == []


def test_a_wire_string_also_marks_a_seam(tmp_path: Path) -> None:
    """The goose / qwen shape: the phase named as a string."""
    path = _write(
        tmp_path,
        "exec.py",
        "async def gate(result):\n"
        "    return await policy_eval('PHASE_TOOL_RESULT', {'result': result})\n",
    )

    assert [entry[1] for entry in scan([path], tmp_path)] == ["gate"]


def test_a_function_with_no_evaluation_is_not_a_seam(tmp_path: Path) -> None:
    """Only functions that build an evaluation are candidates at all."""
    path = _write(tmp_path, "plain.py", "def helper(x):\n    return x + 1\n")

    assert scan([path], tmp_path) == []


def test_an_evaluation_context_without_a_phase_is_not_a_seam(tmp_path: Path) -> None:
    """The ``phase=`` keyword is what makes it an enforcement point."""
    path = _write(
        tmp_path,
        "other.py",
        "def build():\n    return EvaluationContext(content='x')\n",
    )

    assert scan([path], tmp_path) == []


def test_a_nested_seam_is_judged_on_its_own_reachability(tmp_path: Path) -> None:
    """A closure that builds the evaluation is its own seam.

    Attributing it to the enclosing function would let any orphan be
    laundered by wrapping it in a factory that something calls — so the
    inner function is scanned separately and is an orphan when nothing
    mentions it, even though ``build_gate`` itself is called.
    """
    path = _write(
        tmp_path,
        "factory.py",
        "def build_gate():\n"
        "    def _inner(output):\n"
        "        return EvaluationContext(phase=Phase.TOOL_RESULT, content=output)\n"
        "    return None\n"
        "\n"
        "gate = build_gate()\n",
    )

    assert [entry[1] for entry in scan([path], tmp_path)] == ["build_gate._inner"]


def test_a_closure_the_factory_hands_back_counts_as_reached(tmp_path: Path) -> None:
    """The policy-factory shape: ``return _evaluate`` is a real reference.

    This is how every built-in factory policy is written, the recorder in
    ``omnigent/policies/builtins/tool_provenance.py`` included, so the
    rule has to treat it as reached — flagging it would bury the one true
    orphan under dozens of false ones.
    """
    path = _write(
        tmp_path,
        "factory_ok.py",
        "def build_gate():\n"
        "    def _inner(output):\n"
        "        return EvaluationContext(phase=Phase.TOOL_RESULT, content=output)\n"
        "    return _inner\n",
    )

    assert scan([path], tmp_path) == []


# ── the false positives the first draft produced ────────────────────────────


def test_a_callback_passed_by_keyword_counts_as_reached(tmp_path: Path) -> None:
    """The ``CopilotExecutor._on_permission_request`` shape."""
    path = _write(
        tmp_path,
        "copilot.py",
        "class Executor:\n"
        "    async def _on_permission_request(self, req):\n"
        "        return EvaluationContext(phase=Phase.TOOL_CALL, content=req)\n"
        "\n"
        "    def start(self):\n"
        "        return connect(on_permission_request=self._on_permission_request)\n",
    )

    assert scan([path], tmp_path) == []


def test_a_callback_assigned_to_an_attribute_counts_as_reached(tmp_path: Path) -> None:
    """The ``PiExecutor._gate_native_tool`` shape."""
    path = _write(
        tmp_path,
        "pi.py",
        "class Executor:\n"
        "    def wire(self):\n"
        "        self._tool_server._policy_gate = self._gate_native_tool\n"
        "\n"
        "    async def _gate_native_tool(self, name):\n"
        "        return EvaluationContext(phase=Phase.TOOL_CALL, tool_name=name)\n",
    )

    assert scan([path], tmp_path) == []


def test_an_aliased_import_counts_as_reached(tmp_path: Path) -> None:
    """The ``generate_background_title as run_background_title`` shape."""
    seam = _write(
        tmp_path,
        "titles.py",
        "def generate_background_title(text):\n"
        "    return EvaluationContext(phase=Phase.LLM_REQUEST, content=text)\n",
    )
    importer = _write(
        tmp_path,
        "app.py",
        "from titles import generate_background_title as run_background_title\n",
    )

    assert scan([seam, importer], tmp_path) == []


# ── baseline handling ───────────────────────────────────────────────────────


def test_the_baseline_parser_strips_comments_and_blanks(tmp_path: Path) -> None:
    """Reasons live after ``#`` and must not become part of the key."""
    path = tmp_path / "baseline.txt"
    path.write_text(
        "# header comment\n\n  a.py::Thing.method  # because reasons\nb.py::other\n",
        encoding="utf-8",
    )

    assert load_baseline(path) == {"a.py::Thing.method", "b.py::other"}


def test_a_missing_baseline_reads_as_empty(tmp_path: Path) -> None:
    """No file means nothing is allowed, not that everything is."""
    assert load_baseline(tmp_path / "absent.txt") == set()


# ── the live tree ───────────────────────────────────────────────────────────


def test_the_shipped_baseline_lists_exactly_the_orphans_in_the_tree() -> None:
    """The lint passes on ``omnigent/`` — and only because of the baseline.

    Both halves matter. If a new unreachable seam appears the lint fails;
    if the baselined one acquires a caller, the stale-entry check fails
    and the line has to go. A baseline nobody rechecks is how a frozen
    list turns into a blanket exemption.
    """
    assert main(["lint"]) == 0


def test_the_known_orphan_is_still_the_runner_tool_result_gate() -> None:
    """Pin the hole this lint was written to find.

    ``RunnerToolPolicyGate.evaluate_tool_result`` builds a complete
    TOOL_RESULT evaluation and nothing in ``omnigent/`` references it, so
    a locally dispatched builtin tool returns its output to the model
    with the result phase never running. Pinned by name: were the lint to
    silently stop finding it, this asserts loudly instead.
    """
    orphans = {
        f"{relative}::{qualname}"
        for relative, qualname, _ in scan(
            sorted((_REPO_ROOT / "omnigent").rglob("*.py")),
            _REPO_ROOT,
        )
    }

    assert "omnigent/runner/policy.py::RunnerToolPolicyGate.evaluate_tool_result" in orphans


def test_every_baseline_entry_carries_a_reason() -> None:
    """A bare path is a hole hidden, not recorded."""
    lines = [
        line
        for line in _BASELINE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert lines, "the baseline should still describe the known orphan"
    for line in lines:
        entry, _, reason = line.partition("#")
        assert entry.strip(), line
        assert len(reason.strip()) > 40, f"baseline entry needs a real reason: {line}"


@pytest.mark.parametrize("phase", ["PHASE_TOOL_RESULT", "PHASE_TOOL_CALL", "PHASE_REQUEST"])
def test_the_lint_covers_every_phase_not_just_tool_result(phase: str, tmp_path: Path) -> None:
    """The invariant is about unreachable controls, not about one phase."""
    path = _write(
        tmp_path,
        f"seam_{phase.lower()}.py",
        f"async def gate(x):\n    return await policy_eval('{phase}', x)\n",
    )

    assert [entry[1] for entry in scan([path], tmp_path)] == ["gate"]
