"""Decide which project worktrees may be removed — and prove it first.

Projects leave worktrees, branches, browser dependencies and evidence files
behind; only a per-session best-effort removal existed
(``omnigent/server/routes/_host_worktree.py``), so a finished project's
checkouts accumulated until someone cleaned them by hand. Cleaning by hand
is exactly where unintegrated work gets deleted.

The kernel here is the safety argument, and it is deliberately one-sided:
a worktree is ``ELIGIBLE`` only when every rule can be *shown* to hold —
its branch is provably merged into the canonical branch, no open Task owns
it, it has been idle past the retention window, no live session is attached,
and its tree is clean. Anything unknown — a detached HEAD with no branch to
compare, a ``git status`` that failed, a missing timestamp — retains, and
names the reason. There is no code path that deletes on a guess.

The evidence adapter (:func:`collect_worktree_records`) reads only what git
can prove and says so: it never claims knowledge of Tasks or live sessions,
so a caller that has those facts supplies them instead.

CLI::

    python -m omnigent.orchestration.workspace_retention \\
        --repo <path> --canonical <branch> [--apply]

Without ``--apply`` it prints the plan and changes nothing. With ``--apply``
it removes only ``ELIGIBLE`` worktrees, with ``git worktree remove`` and
never ``--force``, and deletes a branch only after re-proving
``merge-base --is-ancestor`` at that moment.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

RETAIN = "RETAIN"
ELIGIBLE = "ELIGIBLE"

#: The branch is not an ancestor of the canonical branch: work would be lost.
BRANCH_NOT_INTEGRATED = "BRANCH_NOT_INTEGRATED"
#: A Task owns this worktree and has not reached a terminal state.
TASK_NOT_CLOSED = "TASK_NOT_CLOSED"
#: Still inside the retention window, or its age cannot be established.
WITHIN_RETENTION_WINDOW = "WITHIN_RETENTION_WINDOW"
#: A session is attached, or the session count is not knowable.
LIVE_SESSION = "LIVE_SESSION"
#: Uncommitted or untracked changes, or a working tree that could not be read.
UNTRACKED_CHANGES = "UNTRACKED_CHANGES"
#: Integration could not be determined at all (detached HEAD, git failure).
INTEGRATION_UNKNOWN = "INTEGRATION_UNKNOWN"

_REASON_ORDER = (
    BRANCH_NOT_INTEGRATED,
    TASK_NOT_CLOSED,
    WITHIN_RETENTION_WINDOW,
    LIVE_SESSION,
    UNTRACKED_CHANGES,
    INTEGRATION_UNKNOWN,
)

#: Task states that release a worktree.
_CLOSED_TASK_STATES = frozenset({"succeeded", "failed", "abandoned", "cancelled", "closed"})

#: git must not hold the caller; a stalled mount fails the read instead.
_GIT_TIMEOUT_S = 30


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Bounds for one cleanup pass.

    :param min_age_s: How long a worktree must have been idle. Default is a
        week: long enough that a paused project is never swept out from under
        its owner.
    :param keep_unintegrated: Retain a branch that is not an ancestor of the
        canonical branch. Turning this off is how an operator says "I know
        this work is disposable"; it still never deletes the branch itself.
    """

    min_age_s: int = 7 * 24 * 3600
    keep_unintegrated: bool = True


@dataclass(frozen=True, slots=True)
class RetentionVerdict:
    """What may be done with one worktree, and why.

    :param path: The worktree directory.
    :param branch: Its branch, or ``None`` for a detached worktree.
    :param outcome: :data:`RETAIN` or :data:`ELIGIBLE`.
    :param reason_codes: Ordered reasons it is retained; empty when eligible.
    :param delete_branch: Whether its branch is provably merged, so removing
        the worktree may take the branch too. Never ``True`` on a retained
        worktree or on an unproven branch.
    """

    path: str
    branch: str | None
    outcome: str
    reason_codes: tuple[str, ...]
    delete_branch: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "branch": self.branch,
            "outcome": self.outcome,
            "reason_codes": list(self.reason_codes),
            "delete_branch": self.delete_branch,
        }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def classify(record: Any, policy: RetentionPolicy, *, now: float) -> RetentionVerdict:
    """
    Decide one worktree's fate.

    :param record: ``{path, branch, task_id, task_state, integrated,
        last_activity_ts, dirty, live_sessions}``. ``integrated`` and
        ``dirty`` are three-valued; ``None`` means "could not be determined"
        and always retains.
    :param policy: Active bounds.
    :param now: Current epoch seconds, injected.
    :returns: The :class:`RetentionVerdict`.
    """
    if not isinstance(record, Mapping):
        return RetentionVerdict("", None, RETAIN, (INTEGRATION_UNKNOWN,), False)
    path = record.get("path")
    branch = record.get("branch")
    if not isinstance(path, str) or not path:
        return RetentionVerdict("", None, RETAIN, (INTEGRATION_UNKNOWN,), False)

    codes: set[str] = set()
    integrated = record.get("integrated")
    if integrated is None:
        codes.add(INTEGRATION_UNKNOWN)
    elif integrated is not True and policy.keep_unintegrated:
        codes.add(BRANCH_NOT_INTEGRATED)

    if record.get("task_id") is not None and record.get("task_state") not in _CLOSED_TASK_STATES:
        codes.add(TASK_NOT_CLOSED)

    activity = record.get("last_activity_ts")
    if not _is_number(activity) or now - float(activity) < policy.min_age_s:
        codes.add(WITHIN_RETENTION_WINDOW)

    sessions = record.get("live_sessions")
    if not isinstance(sessions, int) or isinstance(sessions, bool) or sessions > 0:
        codes.add(LIVE_SESSION)

    # A tree that could not be read is not a clean tree.
    if record.get("dirty") is not False:
        codes.add(UNTRACKED_CHANGES)

    ordered = tuple(code for code in _REASON_ORDER if code in codes)
    eligible = not ordered
    return RetentionVerdict(
        path=path,
        branch=branch if isinstance(branch, str) and branch else None,
        outcome=ELIGIBLE if eligible else RETAIN,
        reason_codes=ordered,
        delete_branch=bool(eligible and integrated is True and isinstance(branch, str) and branch),
    )


def plan_retention(
    records: Iterable[Any], policy: RetentionPolicy, *, now: float
) -> tuple[RetentionVerdict, ...]:
    """Classify every record, preserving input order."""
    return tuple(classify(record, policy, now=now) for record in records)


# ── evidence adapter ──────────────────────────────────────────────


GitRunner = Callable[..., Any]


def _run_git(args: list[str], *, cwd: str | None = None, timeout: float | None = None) -> Any:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout or _GIT_TIMEOUT_S,
        check=False,
    )


def _git(run: GitRunner, args: list[str], *, cwd: str | None = None) -> Any | None:
    try:
        return run(args, cwd=cwd, timeout=_GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, TimeoutError, ValueError):
        return None


def _parse_worktree_list(porcelain: str) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain``; the first record is the main tree."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in porcelain.splitlines():
        if line.startswith("worktree "):
            if current:
                entries.append(current)
            current = {"path": line[len("worktree ") :].strip(), "branch": None}
        elif line.startswith("branch ") and current:
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line.strip() == "detached" and current:
            current["branch"] = None
    if current:
        entries.append(current)
    return entries


def collect_worktree_records(
    repo_path: str,
    *,
    canonical: str,
    run: GitRunner | None = None,
) -> list[dict[str, Any]]:
    """
    Read the git-provable facts about every linked worktree of *repo_path*.

    The main work tree is never listed: it is not a disposable artifact.

    This adapter claims no knowledge it does not have. ``task_id`` is ``None``
    and ``live_sessions`` is ``0`` because git cannot see Tasks or sessions;
    a caller that can must supply those fields itself rather than rely on
    these defaults.

    :param repo_path: Any path inside the repository.
    :param canonical: Branch that integration is proven against, e.g. ``main``.
    :param run: Injectable process runner, so tests need no git.
    :returns: One record per linked worktree, in git's own order.
    """
    runner = run or _run_git
    listing = _git(runner, ["worktree", "list", "--porcelain"], cwd=repo_path)
    if listing is None or getattr(listing, "returncode", 1) != 0:
        return []
    entries = _parse_worktree_list(getattr(listing, "stdout", "") or "")
    records: list[dict[str, Any]] = []
    for entry in entries[1:]:
        path, branch = entry["path"], entry["branch"]

        status = _git(runner, ["status", "--porcelain"], cwd=path)
        if status is None or getattr(status, "returncode", 1) != 0:
            dirty: bool | None = None
        else:
            dirty = bool((getattr(status, "stdout", "") or "").strip())

        integrated: bool | None = None
        if branch:
            ancestry = _git(
                runner, ["merge-base", "--is-ancestor", branch, canonical], cwd=repo_path
            )
            code = getattr(ancestry, "returncode", None) if ancestry is not None else None
            if code == 0:
                integrated = True
            elif code == 1:
                integrated = False

        activity: float | None = None
        log = _git(runner, ["log", "-1", "--format=%ct"], cwd=path)
        if log is not None and getattr(log, "returncode", 1) == 0:
            try:
                activity = float((getattr(log, "stdout", "") or "").strip())
            except ValueError:
                activity = None

        records.append(
            {
                "path": path,
                "branch": branch,
                "task_id": None,
                "task_state": None,
                "integrated": integrated,
                "last_activity_ts": activity,
                "dirty": dirty,
                "live_sessions": 0,
            }
        )
    return records


# ── CLI ───────────────────────────────────────────────────────────

_ASSUMPTIONS = (
    "git-only evidence: no Task binding is known to this pass",
    "git-only evidence: no live session attachment is known to this pass",
)

_USAGE = (
    "usage: python -m omnigent.orchestration.workspace_retention "
    "--repo <path> --canonical <branch> [--apply] [--min-age-days N]"
)


def _parse_argv(argv: list[str]) -> dict[str, Any] | None:
    options: dict[str, Any] = {"apply": False, "min_age_days": 7}
    pending = list(argv)
    while pending:
        flag = pending.pop(0)
        if flag == "--apply":
            options["apply"] = True
            continue
        if not pending:
            return None
        value = pending.pop(0)
        if flag == "--repo":
            options["repo"] = value
        elif flag == "--canonical":
            options["canonical"] = value
        elif flag == "--min-age-days":
            try:
                options["min_age_days"] = float(value)
            except ValueError:
                return None
        else:
            return None
    if not options.get("repo") or not options.get("canonical"):
        return None
    return options


def main(argv: list[str], *, run: GitRunner | None = None, now: float | None = None) -> int:
    """
    Print the retention plan, and with ``--apply`` carry out only its removals.

    :param argv: Command-line arguments.
    :param run: Injectable git runner.
    :param now: Injected clock.
    :returns: 0 on success, 1 when an applied removal failed, 2 on usage error.
    """
    options = _parse_argv(argv)
    if options is None:
        sys.stderr.write(_USAGE + "\n")
        return 2
    runner = run or _run_git
    reference = time.time() if now is None else now
    policy = RetentionPolicy(min_age_s=int(options["min_age_days"] * 24 * 3600))
    records = collect_worktree_records(options["repo"], canonical=options["canonical"], run=runner)
    plan = plan_retention(records, policy, now=reference)
    report: dict[str, Any] = {
        "repo": options["repo"],
        "canonical": options["canonical"],
        "applied": bool(options["apply"]),
        "assumptions": list(_ASSUMPTIONS),
        "plan": [verdict.to_dict() for verdict in plan],
        "removed": [],
        "deleted_branches": [],
        "failures": [],
    }
    if not options["apply"]:
        print(json.dumps(report, ensure_ascii=False))
        return 0

    for verdict in plan:
        if verdict.outcome != ELIGIBLE:
            continue
        # Never --force: a worktree git considers unsafe to remove is a
        # worktree this pass has misjudged, and git refusing is the backstop.
        removal = _git(runner, ["worktree", "remove", verdict.path], cwd=options["repo"])
        if removal is None or getattr(removal, "returncode", 1) != 0:
            report["failures"].append(
                {
                    "path": verdict.path,
                    "error": (
                        getattr(removal, "stderr", "") or "git worktree remove failed"
                    ).strip()[:500],
                }
            )
            continue
        report["removed"].append(verdict.path)
        if not verdict.delete_branch or not verdict.branch:
            continue
        # Re-prove integration now, not from the plan: the canonical branch
        # may have moved since the facts were gathered.
        ancestry = _git(
            runner,
            ["merge-base", "--is-ancestor", verdict.branch, options["canonical"]],
            cwd=options["repo"],
        )
        if ancestry is None or getattr(ancestry, "returncode", 1) != 0:
            continue
        deletion = _git(runner, ["branch", "-d", verdict.branch], cwd=options["repo"])
        if deletion is not None and getattr(deletion, "returncode", 1) == 0:
            report["deleted_branches"].append(verdict.branch)
        else:
            report["failures"].append(
                {
                    "branch": verdict.branch,
                    "error": (getattr(deletion, "stderr", "") or "git branch -d failed").strip()[
                        :500
                    ],
                }
            )
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report["failures"] else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    raise SystemExit(main(sys.argv[1:]))
