"""Workspace surveys that real workers ran and the lifecycle refused.

Every command below is the shape of a ``sys_os_shell`` call that ended in
``task_declaration_required`` in the live store between 2026-09-05 and
2026-09-14 (100 refusals; 95 of them still classified as mutations by the
source at ``9f94e2aa3``). Paths are anonymized, structure is verbatim. None
of them can change a file: they chain directory switches, ``git`` reads,
listings and ``find`` tests, and at most send stderr to the null device.

Every refusal cost a full model turn — and, because the worker then
declared a task just to be allowed to look around, usually two.
"""

from __future__ import annotations

import os

import pytest

import omnigent.runtime.capability_activation as capability_activation
from omnigent.runtime.capability_activation import (
    AutonomousLifecycleState,
    is_read_only_command_call,
)

_SURVEYS = [
    "git status --short",
    "git status --porcelain",
    "git status --porcelain | head -30",
    (
        "cd /work/repo && git log --oneline -5 && echo '--- STATUS ---' && "
        "git status --porcelain && echo '--- TREE ---' && ls -la"
    ),
    (
        "cd /work/wt/p2 && pwd && git status --porcelain && git log --oneline -5 && "
        "find . -path ./.git -prune -o -type f -print | head -100"
    ),
    "git -C /work/wt/p3 status --short",
    "git -C /work/repo log --oneline -3; git -C /work/repo status --porcelain | head",
    "ls -la /work/reviews/ 2>/dev/null | tail -20",
    "ls -la /work/reviews/ 2> /dev/null | tail -20",
    (
        "stat -c '%s %n' /work/explore/REPORT.md /work/reviews/*.diff 2>&1; "
        "echo '--- worktrees ---'; ls /work/wt"
    ),
    "test -d /work/canary && echo EXISTS || echo MISSING",
    "[ -f /work/marker.txt ] && echo present",
    (
        "cd /work/repo && echo '=== BRANCHES ===' && git branch -v --list 'phase/*' && "
        "echo '=== MAIN ===' && git log --oneline -3 main && git worktree list"
    ),
    (
        "git rev-parse HEAD && git merge-base --is-ancestor 4157d20e ccaab769 && "
        "git log --oneline 4157d20e..HEAD && git diff --stat 4157d20e ccaab769 && "
        "git status --porcelain"
    ),
    (
        "cd /work/wt/p4 && git rev-parse --abbrev-ref HEAD && git log --oneline -8 && "
        "git diff -- test/index.js"
    ),
    (
        "set -e; git status --porcelain | head -30; "
        "find /work/wt -newermt '-40 minutes' -type f -not -path '*/.git/*'"
    ),
    "ls -la /work/wt/marker.txt 2>&1",
    "wc -c -l /work/explore/REPORT.md /work/reviews/verdict.md",
    "cd /work && ls -laR . | head -100",
    (
        "cd /work/wt/p5 && git log --oneline -5 && echo ---STATUS--- && "
        "git status --porcelain && echo ---FILES--- && ls"
    ),
    "git branch -a && git remote -v && git tag -l && git stash list",
    "git config --get user.name; git --no-pager log -1 --format=%H",
]

_WRITES = [
    "cat > /work/state/DECISIONS.md <<'MD'\n# title\nMD",
    "cd /work/repo && git worktree add -b phase/p2 /work/wt/p2 297a5ba && git worktree list",
    "cd /work && mkdir -p reviews/rev-a && git -C wt/p5 diff 6d9a178 06814e6 > reviews/p5.diff",
    "git add index.html app.mjs && git diff --cached --stat",
    "export PATH=/work/toolchain/go/bin:$PATH; go version",
    "set PATH=C:/untrusted && git status --short",
    "rmdir /s /q D:/work/scratch && echo SCRATCH_REMOVED",
    "python3 -c 'print(open(\"/work/BRIEF.md\").read()[0:26000])'",
    "cd /work/wt && git status --porcelain && node -e \"require('fs').rmSync('x')\"",
    "git -c core.pager=less log -1",
    "git branch -D main",
    "git branch feature/new",
    "git stash",
    "git stash pop",
    "git tag v1.2.3",
    "git remote add origin https://example.invalid/r.git",
    "git config user.email a@example.invalid",
    "find . -name '*.pyc' -delete",
    "find . -newermt '-1 day' -exec rm {} ;",
    "ls -la > listing.txt",
    "ls -la 2> errors.txt",
    "cd /work && for w in a b; do git -C $w status; done",
    "git log --output=/tmp/log.txt",
    "sudo ls /root",
]


@pytest.mark.parametrize("command", _SURVEYS)
def test_workspace_survey_compounds_are_read_only(command: str) -> None:
    """A worker may look around before declaring; no turn is spent on a refusal."""
    assert is_read_only_command_call("sys_os_shell", {"command": command}), command
    state = AutonomousLifecycleState()
    assert state.preflight("sys_os_shell", {"command": command}) is None


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe syntax and NUL device are Windows-only")
def test_windows_cmd_workspace_survey_is_read_only() -> None:
    command = (
        "cd /d D:/work/wt/slice3 && git log --oneline -3 && git status --porcelain && "
        "dir /b /s src 2>nul"
    )
    assert is_read_only_command_call("sys_os_shell", {"command": command})


@pytest.mark.parametrize("command", _WRITES)
def test_anything_that_can_write_still_needs_a_declared_task(command: str) -> None:
    """Redirection to a file, Git mutations, unparseable interpreters, ``sudo``
    and env prefixes stay mutations — the widening is structural, not lenient."""
    assert not is_read_only_command_call("sys_os_shell", {"command": command}), command
    blocked = AutonomousLifecycleState().preflight("sys_os_shell", {"command": command})
    assert blocked is not None and blocked["error"] == "task_declaration_required"


def test_survey_after_check_does_not_reopen_the_mutation_generation() -> None:
    """The same rule keeps ``task_close`` reachable after a compound evidence read."""
    state = AutonomousLifecycleState(active_task_id="task-1")
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    state.record_tool_result("task_check", {"task_id": "task-1", "outcome": "passed"}, {"ok": 1})
    survey = "cd /work/wt && git status --porcelain && ls -la out/ 2>/dev/null"
    assert state.record_tool_result("shell", {"command": survey}, {"exit_code": 0}) is None
    assert state.mutation_generation == state.checked_generation == 1
    assert state.preflight("task_close", {"task_id": "task-1", "state": "succeeded"}) is None


def test_windows_null_device_spelling_is_not_trusted_on_a_posix_host(monkeypatch) -> None:
    """WSL treats ``nul`` as an ordinary filename, unlike native Windows."""
    monkeypatch.setattr(capability_activation, "_HOST_IS_WINDOWS", False)
    assert not is_read_only_command_call("sys_os_shell", {"command": "echo x >nul"})
    assert is_read_only_command_call("sys_os_shell", {"command": "echo x >/dev/null"})
