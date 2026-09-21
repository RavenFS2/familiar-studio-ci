"""Recognized-safe structure for the Git and ``find`` reads workers actually run.

The allowlist is a whitelist: every form below that is recognized safe is a
command whose every effect is a read (listing refs, printing a diff, testing
files), and every form that is not stays subject to the DENY/ASK scan. The
positive forms are the ones the lifecycle classifier refused in the live
store; the negative forms are the mutations that share a subcommand with
them (``git branch`` lists or deletes, ``git stash`` lists or pushes).
"""

from __future__ import annotations

import pytest

from omnigent.policies.builtins.orchestration import (
    _is_recognized_safe,
    _resolve_invocations,
    blast_radius,
)
from tests.policies.builtins.test_orchestration import _action, _sh


def _tokens(command: str) -> list[str]:
    invocations = _resolve_invocations(command)
    assert len(invocations) == 1, command
    return invocations[0].tokens


@pytest.mark.parametrize(
    "command",
    [
        "git -C /work/repo status --short",
        "git -C /work/repo log --oneline -3",
        "git --no-pager log -1 --format=%H",
        "git status --porcelain",
        "git status --porcelain=v2 --branch",
        "git rev-parse --abbrev-ref HEAD",
        "git rev-parse --show-toplevel",
        "git merge-base --is-ancestor 4157d20e ccaab769",
        "git diff --stat 4157d20e ccaab769 -- test/index.js",
        "git diff --name-only HEAD~1 -- src",
        "git log --oneline 4157d20e..HEAD",
        "git log -n 5 --date=short",
        "git branch",
        "git branch -a",
        "git branch -v --list phase/*",
        "git branch --show-current",
        "git remote",
        "git remote -v",
        "git remote show origin",
        "git remote get-url origin",
        "git tag",
        "git tag -l",
        "git tag --list v1.*",
        "git stash list",
        "git stash show -p",
        "git config --get user.name",
        "git config --list",
        "git reflog",
        "git reflog show -5",
        "git rev-list --count HEAD",
        "git for-each-ref refs/heads",
        "git check-ignore -v build/",
        "find . -path ./.git -prune -o -type f -print",
        "find /work -newermt '-40 minutes' -type f -not -path '*/.git/*'",
        "find . -mtime -1 -name '*.py'",
        "find . -type f -printf '%s %p\\n'",
    ],
)
def test_git_and_find_reads_are_recognized_safe(command: str) -> None:
    assert _is_recognized_safe(_tokens(command)), command


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=less log -1",
        "git -C /work/repo worktree remove ../tree",
        "git -C",
        "git branch -D main",
        "git branch -d merged",
        "git branch -m old new",
        "git branch feature/new",
        "git branch --list -D main",
        "git remote add origin https://example.invalid/r.git",
        "git remote set-url origin https://example.invalid/r.git",
        "git remote rm origin",
        "git tag v1.2.3",
        "git tag -d v1",
        "git stash",
        "git stash pop",
        "git stash drop",
        "git stash push -m wip",
        "git config user.email a@example.invalid",
        "git config --global --add safe.directory /work",
        "git config --unset user.name",
        "git reflog expire --all",
        "git reflog delete HEAD@{1}",
        "git log --output=/tmp/log.txt",
        "git diff -O /tmp/order",
        "find . -name '*.pyc' -delete",
        "find . -newermt '-1 day' -exec rm {} ;",
        "find . -type f -fprintf /tmp/out '%p'",
    ],
)
def test_git_and_find_mutations_are_not_recognized_safe(command: str) -> None:
    assert not _is_recognized_safe(_tokens(command)), command


@pytest.mark.parametrize(
    "command",
    ["git branch -D main", "git stash drop", "git tag -d v1", "git remote rm origin"],
)
def test_widened_reads_do_not_relax_the_autonomous_policy_on_their_mutating_siblings(
    command: str,
) -> None:
    result = blast_radius(autonomous_mode=True)(_sh(command), {})
    assert _action(result) in {"ASK", "DENY"}, (command, result)
