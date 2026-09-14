#!/usr/bin/env python3
"""Offline regression test: `pr-size.yml` checkout must be least-privilege.

`pr-size.yml` runs as `pull_request_target` against a private repository, so
its `actions/checkout` step authenticates with the job's `GITHUB_TOKEN`. If
the workflow declares a `permissions:` block at all (it does, for
`pull-requests: write` / `issues: write`) then every scope it does NOT list
is implicitly `none` -- there is no partial-declare-plus-default-rest in
GitHub Actions. Omitting `contents` therefore does not "leave it at the
repo default"; it revokes read access to the repository outright and the
checkout step fails before the size-labeling script ever runs.

This test parses the actual YAML (not a copy) and fails if the job that
performs the checkout does not have an effective, explicit
`contents: read` permission -- catching both "omitted entirely" and
"escalated past least privilege" (e.g. `contents: write`, `write-all`).
"""

from __future__ import annotations

import pathlib
import unittest

import yaml

WORKFLOWS_DIR = pathlib.Path(__file__).resolve().parents[3] / ".github" / "workflows"
PR_SIZE_YML = WORKFLOWS_DIR / "pr-size.yml"


def _load(path: pathlib.Path) -> dict:
    with path.open() as fh:
        return yaml.safe_load(fh)


def _uses_checkout(job: dict) -> bool:
    steps = job.get("steps") or []
    return any(
        isinstance(step, dict)
        and isinstance(step.get("uses"), str)
        and "actions/checkout" in step["uses"]
        for step in steps
    )


def _effective_contents_permission(doc: dict, job: dict) -> str | None:
    """Return the effective `contents` permission for `job`, or None if
    unset/undeclared. Job-level `permissions` fully overrides workflow-level
    when present (GitHub Actions semantics -- it does not merge)."""

    def contents_of(perms) -> tuple[bool, str | None]:
        if perms is None:
            return False, None
        if isinstance(perms, str):
            # e.g. "read-all" / "write-all" grants every scope.
            return True, "read" if perms == "read-all" else "write"
        if isinstance(perms, dict):
            return True, perms.get("contents")
        return False, None

    job_declared, job_contents = contents_of(job.get("permissions"))
    if job_declared:
        return job_contents
    _, wf_contents = contents_of(doc.get("permissions"))
    return wf_contents


class PrSizeCheckoutPermissionsTest(unittest.TestCase):
    def test_checkout_job_declares_least_privilege_contents_read(self) -> None:
        doc = _load(PR_SIZE_YML)
        jobs = doc.get("jobs") or {}
        checkout_jobs = {name: job for name, job in jobs.items() if _uses_checkout(job)}
        self.assertTrue(checkout_jobs, "pr-size.yml has no job that checks out code")

        for name, job in checkout_jobs.items():
            effective = _effective_contents_permission(doc, job)
            self.assertEqual(
                effective,
                "read",
                f"job '{name}' in pr-size.yml must declare an effective "
                f"'contents: read' permission for its checkout step "
                f"(got {effective!r}); the workflow's own permissions "
                f"block already declares pull-requests/issues scopes, "
                f"which makes every undeclared scope (including "
                f"'contents') implicitly 'none', so checkout fails "
                f"outright on this private repo without an explicit grant",
            )

    def test_pull_request_target_trigger_unchanged(self) -> None:
        # Guard against accidentally widening the trigger while fixing
        # permissions -- this workflow must still run as
        # pull_request_target (base-repo context, never PR-head code) so a
        # fork PR cannot weaken its own size label.
        doc = _load(PR_SIZE_YML)
        self.assertIn("pull_request_target", doc.get("on") or doc.get(True) or {})


if __name__ == "__main__":
    unittest.main()
