"""Cleanup that cannot delete unintegrated, live, or unproven work."""

import json
from types import SimpleNamespace

import pytest

from omnigent.orchestration.workspace_retention import (
    BRANCH_NOT_INTEGRATED,
    ELIGIBLE,
    INTEGRATION_UNKNOWN,
    LIVE_SESSION,
    RETAIN,
    TASK_NOT_CLOSED,
    UNTRACKED_CHANGES,
    WITHIN_RETENTION_WINDOW,
    RetentionPolicy,
    classify,
    collect_worktree_records,
    main,
    plan_retention,
)

NOW = 1_800_000_000.0
OLD = NOW - 30 * 24 * 3600
POLICY = RetentionPolicy()


def record(**overrides):
    """A worktree that every rule agrees is safe to remove."""
    return {
        "path": "/repo-worktrees/done",
        "branch": "feature/done",
        "task_id": None,
        "task_state": None,
        "integrated": True,
        "last_activity_ts": OLD,
        "dirty": False,
        "live_sessions": 0,
        **overrides,
    }


def test_an_integrated_idle_aged_clean_worktree_is_eligible():
    verdict = classify(record(), POLICY, now=NOW)
    assert verdict.outcome == ELIGIBLE
    assert verdict.reason_codes == ()
    assert verdict.path == "/repo-worktrees/done"
    # Its branch is provably merged, so the branch may go with it.
    assert verdict.delete_branch is True


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"integrated": False}, BRANCH_NOT_INTEGRATED),
        ({"integrated": None}, INTEGRATION_UNKNOWN),
        ({"task_id": "t1", "task_state": "running"}, TASK_NOT_CLOSED),
        ({"task_id": "t1", "task_state": None}, TASK_NOT_CLOSED),
        ({"last_activity_ts": NOW - 60}, WITHIN_RETENTION_WINDOW),
        ({"last_activity_ts": None}, WITHIN_RETENTION_WINDOW),
        ({"live_sessions": 1}, LIVE_SESSION),
        ({"live_sessions": None}, LIVE_SESSION),
        ({"dirty": True}, UNTRACKED_CHANGES),
        ({"dirty": None}, UNTRACKED_CHANGES),
    ],
)
def test_every_doubt_retains_and_names_itself(overrides, code):
    verdict = classify(record(**overrides), POLICY, now=NOW)
    assert verdict.outcome == RETAIN
    assert code in verdict.reason_codes
    assert verdict.delete_branch is False


def test_a_closed_task_does_not_hold_a_worktree():
    for state in ("succeeded", "failed", "abandoned", "cancelled"):
        verdict = classify(record(task_id="t1", task_state=state), POLICY, now=NOW)
        assert verdict.outcome == ELIGIBLE, state


def test_reason_codes_are_ordered_and_complete():
    verdict = classify(
        record(
            integrated=None,
            task_id="t1",
            task_state="running",
            last_activity_ts=NOW,
            dirty=True,
            live_sessions=2,
        ),
        POLICY,
        now=NOW,
    )
    assert verdict.reason_codes == (
        TASK_NOT_CLOSED,
        WITHIN_RETENTION_WINDOW,
        LIVE_SESSION,
        UNTRACKED_CHANGES,
        INTEGRATION_UNKNOWN,
    )


def test_policy_bounds_are_honoured():
    young = record(last_activity_ts=NOW - 3600)
    assert classify(young, RetentionPolicy(min_age_s=60), now=NOW).outcome == ELIGIBLE
    unintegrated = record(integrated=False)
    assert classify(unintegrated, POLICY, now=NOW).outcome == RETAIN
    # Opting out of the integration rule still never deletes the branch.
    relaxed = classify(unintegrated, RetentionPolicy(keep_unintegrated=False), now=NOW)
    assert relaxed.outcome == ELIGIBLE and relaxed.delete_branch is False


def test_a_malformed_record_retains_rather_than_raising():
    for bad in ({}, {"path": ""}, {"path": 5}, "not-a-record"):
        verdict = classify(bad, POLICY, now=NOW)
        assert verdict.outcome == RETAIN and verdict.reason_codes


def test_plan_preserves_input_order():
    records = [record(path=f"/w/{index}", integrated=index != 1) for index in range(3)]
    plan = plan_retention(records, POLICY, now=NOW)
    assert [verdict.path for verdict in plan] == ["/w/0", "/w/1", "/w/2"]
    assert [verdict.outcome for verdict in plan] == [ELIGIBLE, RETAIN, ELIGIBLE]


# ── evidence adapter ──────────────────────────────────────────────

PORCELAIN = (
    "worktree /repo\nHEAD abc\nbranch refs/heads/main\n\n"
    "worktree /repo-worktrees/done\nHEAD def\nbranch refs/heads/feature/done\n\n"
    "worktree /repo-worktrees/wip\nHEAD 123\nbranch refs/heads/feature/wip\n\n"
    "worktree /repo-worktrees/detached\nHEAD 456\ndetached\n\n"
)


def fake_git(*, dirty=(), ancestors=("feature/done",), fail=()):
    calls = []

    def run(args, *, cwd=None, timeout=None):
        calls.append(tuple(args))
        if args[:2] == ["worktree", "list"]:
            return SimpleNamespace(returncode=0, stdout=PORCELAIN, stderr="")
        if args[0] == "status":
            if cwd in fail:
                return SimpleNamespace(returncode=128, stdout="", stderr="not a repo")
            return SimpleNamespace(
                returncode=0, stdout=" M file.py\n" if cwd in dirty else "", stderr=""
            )
        if args[0] == "merge-base":
            return SimpleNamespace(returncode=0 if args[-2] in ancestors else 1, stdout="")
        if args[0] == "log":
            return SimpleNamespace(returncode=0, stdout=f"{int(OLD)}\n", stderr="")
        if args[0] == "worktree" and args[1] == "remove":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "branch":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected git call: {args}")

    run.calls = calls
    return run


def test_adapter_reads_git_facts_and_never_lists_the_main_worktree():
    run = fake_git(dirty=("/repo-worktrees/wip",))
    records = collect_worktree_records("/repo", canonical="main", run=run)
    assert [item["path"] for item in records] == [
        "/repo-worktrees/done",
        "/repo-worktrees/wip",
        "/repo-worktrees/detached",
    ]
    done, wip, detached = records
    assert done["branch"] == "feature/done" and done["integrated"] is True
    assert done["dirty"] is False and done["last_activity_ts"] == OLD
    assert wip["integrated"] is False and wip["dirty"] is True
    # A detached worktree has no branch to prove integrated, so it is unknown.
    assert detached["branch"] is None and detached["integrated"] is None
    # Integration is proven against the canonical branch, per worktree branch.
    assert ("merge-base", "--is-ancestor", "feature/done", "main") in run.calls
    assert ("merge-base", "--is-ancestor", "feature/wip", "main") in run.calls


def test_adapter_reports_unknown_when_git_cannot_answer():
    run = fake_git(fail=("/repo-worktrees/done",))
    records = collect_worktree_records("/repo", canonical="main", run=run)
    assert records[0]["dirty"] is None
    assert classify(records[0], POLICY, now=NOW).outcome == RETAIN


def test_adapter_does_not_claim_knowledge_of_tasks_or_sessions():
    records = collect_worktree_records("/repo", canonical="main", run=fake_git())
    assert all(item["task_id"] is None for item in records)
    assert all(item["live_sessions"] == 0 for item in records)


# ── CLI ───────────────────────────────────────────────────────────


def test_cli_prints_the_plan_and_removes_nothing_by_default(capsys):
    run = fake_git()
    assert main(["--repo", "/repo", "--canonical", "main"], run=run, now=NOW) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is False
    outcomes = {item["path"]: item["outcome"] for item in report["plan"]}
    assert outcomes["/repo-worktrees/done"] == ELIGIBLE
    assert outcomes["/repo-worktrees/wip"] == RETAIN
    assert report["assumptions"]
    assert not any(call[:2] == ("worktree", "remove") for call in run.calls)


def test_cli_apply_removes_only_eligible_worktrees_and_never_forces(capsys):
    run = fake_git()
    assert main(["--repo", "/repo", "--canonical", "main", "--apply"], run=run, now=NOW) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is True
    assert report["removed"] == ["/repo-worktrees/done"]
    assert report["deleted_branches"] == ["feature/done"]
    removals = [call for call in run.calls if call[:2] == ("worktree", "remove")]
    assert removals == [("worktree", "remove", "/repo-worktrees/done")]
    assert all("--force" not in call for call in run.calls)
    # A branch is deleted with the safe flag, after its own fresh ancestry check.
    assert ("branch", "-d", "feature/done") in run.calls


def test_cli_apply_keeps_the_worktree_when_removal_fails(capsys):
    run = fake_git()
    original = run

    def failing(args, *, cwd=None, timeout=None):
        if args[:2] == ["worktree", "remove"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="worktree is locked")
        return original(args, cwd=cwd, timeout=timeout)

    failing.calls = run.calls
    assert main(["--repo", "/repo", "--canonical", "main", "--apply"], run=failing, now=NOW) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["removed"] == []
    assert report["failures"][0]["path"] == "/repo-worktrees/done"
    # The branch of a worktree that is still there is never deleted.
    assert not any(call[:2] == ("branch", "-d") for call in failing.calls)


def test_cli_usage_errors_are_explicit(capsys):
    assert main([], run=fake_git(), now=NOW) == 2
    assert main(["--repo", "/repo"], run=fake_git(), now=NOW) == 2
    assert "usage" in capsys.readouterr().err.lower()
