#!/usr/bin/env python3
"""Publish a tree from this private repository to a public CI mirror.

Why this exists
---------------
Heavy test runs should not depend on one laptop's RAM and disk. GitHub Actions
gives private repositories 2 000 free Linux minutes a month, which this test
matrix burns through in a handful of full runs; public repositories have no
minute cap at all. So the suite runs on a *public mirror* of the code, while
the repository people actually develop in stays private.

What it publishes
-----------------
The exact source tree, with one substitution: ``.github/workflows/`` is
replaced by the single workflow in ``deploy/mirror-ci/fs-remote-tests.yml``.
The upstream project ships ~80 workflows (release publishing, container image
pushes, Discord rotations) that expect credentials this mirror deliberately
does not have; inheriting them would produce a wall of red runs and, worse,
invite someone to add the secrets they ask for.

The mirror commit is built through a scratch index -- no checkout, and no
working tree is touched, so the source branch is left exactly as it was.

Publishing is irreversible
--------------------------
Anything pushed to a public mirror is public and, in practice, permanent. Use
``--dry-run`` to see exactly what would be published. The secret scan below is
a backstop against an accident, not a licence: it matches known credential
*shapes*, and no such scan recognises every secret.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Where the mirror's sole workflow comes from, relative to the repository root.
WORKFLOW_SOURCE = "deploy/mirror-ci/fs-remote-tests.yml"
# Where it lands in the published tree.
WORKFLOW_TARGET = ".github/workflows/fs-remote-tests.yml"

# Credential shapes worth refusing to publish. Deliberately narrow: a pattern
# that fired on the word "token" would cry wolf on every line of the auth code
# and train everyone to pass the override by reflex.
SECRET_PATTERNS = (
    ("OpenAI-style key", r"\bsk-[A-Za-z0-9]{20,}"),
    ("Anthropic key", r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    ("GitHub token", r"\b(gh[pousr])_[A-Za-z0-9]{20,}"),
    ("GitHub fine-grained PAT", r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    ("Google API key", r"\bAIza[0-9A-Za-z_-]{30,}"),
    ("Slack token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
    ("AWS access key id", r"\bAKIA[0-9A-Z]{16}\b"),
    ("Private key block", r"-----BEGIN ([A-Z]+ )?PRIVATE KEY"),
)

# Paths that must never reach a public tree even when they trip no pattern:
# a dotenv file is where a secret ends up next. Committed *templates*
# (.env.example and friends) are exempt -- they hold placeholders by
# definition, and flagging them only teaches people to ignore this gate.
FORBIDDEN_PATH_RE = re.compile(
    r"(^|/)[.]env(?![.](example|template|sample|dist)$)([.][^/]*)?$"
    r"|(^|/)[.]netrc$"
    r"|(^|/)id_(rsa|ed25519)$"
    r"|(^|/)[.]pypirc$"
)


class SyncError(RuntimeError):
    """A refusal or a failed git step, reported without a traceback."""


def git(*args, cwd, env=None):
    """Run one git command and return stdout, raising :class:`SyncError` on failure."""
    proc = subprocess.run(
        ("git", *args),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        joined = " ".join(args)
        raise SyncError(f"git {joined} failed ({proc.returncode}):\n{proc.stderr.strip()}")
    return proc.stdout


def repo_root(start):
    return Path(git("rev-parse", "--show-toplevel", cwd=start).strip())


def base_env():
    env = dict(os.environ)
    # commit-tree needs an identity; a neutral fallback keeps the script usable
    # from an automation context with no configured git user.
    env.setdefault("GIT_AUTHOR_NAME", "fs-mirror-sync")
    env.setdefault("GIT_AUTHOR_EMAIL", "fs-mirror-sync@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "fs-mirror-sync")
    env.setdefault("GIT_COMMITTER_EMAIL", "fs-mirror-sync@localhost")
    return env


def _path_batches(paths, limit=12_000):
    """Yield path groups that stay below Windows' process argv limit."""
    batch = []
    size = 0
    for path in paths:
        cost = len(path.encode("utf-8")) + 3
        if batch and size + cost > limit:
            yield batch
            batch = []
            size = 0
        batch.append(path)
        size += cost
    if batch:
        yield batch


def scan_tree_for_secrets(root, commit, baseline=None):
    """Return human-readable findings for the tree at *commit*; empty means clean.

    Scans the committed tree rather than the working directory, so what is
    checked is exactly what would be published.

    *baseline* is the point past which this repository diverges from code that
    is already public (for this fork, the public upstream). Given one, only the
    diverging files are scanned. That is not a shortcut -- it is what makes the
    gate mean anything: the upstream tree carries redaction tests, sandbox leak
    canaries and dotenv templates full of credential-shaped strings, and a scan
    that reports those every single time teaches everyone to pass the override
    without reading it.
    """
    findings = []

    if baseline is None:
        paths = git("ls-tree", "-r", "--name-only", commit, cwd=root).splitlines()
    else:
        base = git("rev-parse", "--verify", baseline + "^{commit}", cwd=root).strip()
        paths = git("diff", "--name-only", base + "..." + commit, cwd=root).splitlines()
        print(f"  baseline {base[:12]}: {len(paths)} diverging file(s) to scan")

    for path in paths:
        if FORBIDDEN_PATH_RE.search(path):
            findings.append("forbidden path in tree: " + path)

    if baseline is not None and not paths:
        return findings

    for label, pattern in SECRET_PATTERNS:
        # -I skips binary blobs, and -e is required because a pattern may
        # begin with a dash (the private-key header does). Exit 1 means "no
        # match", which is the outcome we want, so this cannot go through git().
        hits = []
        for batch in _path_batches(paths):
            proc = subprocess.run(
                ("git", "grep", "-I", "-n", "-E", "-e", pattern, commit, "--", *batch),
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0 and proc.stdout.strip():
                hits.extend(proc.stdout.strip().splitlines())
            elif proc.returncode not in (0, 1):
                raise SyncError(f"git grep failed for {label}:\n{proc.stderr.strip()}")
        if hits:
            shown = "\n    ".join(hit[:200] for hit in hits[:5])
            more = f"\n    ... and {len(hits) - 5} more" if len(hits) > 5 else ""
            findings.append(f"{label}:\n    {shown}{more}")

    return findings


NULL_SHA = "0" * 40


def build_mirror_commit(root, source_commit, workflow):
    """Write the mirror tree through a scratch index and return the new commit sha.

    The scratch index is why no checkout is needed: the source branch, and any
    worktree sitting on it, are untouched.
    """
    blob = git("hash-object", "-w", "--", str(workflow), cwd=root).strip()

    with tempfile.TemporaryDirectory(prefix="fs-mirror-index-") as tmp:
        env = base_env()
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")

        git("read-tree", source_commit, cwd=root, env=env)

        # Replace every inherited workflow with ours. A null object id in
        # --index-info is the scriptable way to drop an index entry; it needs
        # no work tree and no override flag.
        inherited = git("ls-files", "--", ".github/workflows", cwd=root, env=env).splitlines()
        lines = [f"0 {NULL_SHA}\t{path}" for path in inherited]
        lines.append(f"100644 {blob}\t{WORKFLOW_TARGET}")
        # Bytes, not text: in text mode Python rewrites each newline to the
        # platform line ending, and on Windows the trailing CR lands inside
        # the path. git then reports "Ignoring path ..." for every entry,
        # exits 0, and leaves the index untouched -- a silent no-op that
        # would publish the upstream workflows anyway.
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        proc = subprocess.run(
            ("git", "update-index", "--index-info"),
            cwd=root,
            env=env,
            input=payload,
            capture_output=True,
        )
        stderr = proc.stderr.decode("utf-8", "replace")
        if proc.returncode != 0:
            raise SyncError("could not rewrite .github/workflows:\n" + stderr.strip())
        if "Ignoring path" in stderr:
            raise SyncError("git update-index ignored index entries:\n" + stderr.strip())

        tree = git("write-tree", cwd=root, env=env).strip()

    entries = subprocess.check_output(
        ["git", "ls-tree", "-rz", "--full-tree", source_commit], cwd=root
    ).split(b"\0")
    product = b"".join(
        entry + b"\0"
        for entry in entries
        if entry and not entry.split(b"\t", 1)[1].startswith(b".github/workflows/")
    )
    product_digest = hashlib.sha256(product).hexdigest()
    subject = git("log", "-1", "--format=%s", source_commit, cwd=root).strip()
    message = (
        f"CI mirror of {source_commit[:12]}\n"
        "\n"
        f"Source subject: {subject}\n"
        f"Source-Commit: {source_commit}\n"
        f"Product-Tree-SHA256: {product_digest}\n"
        f"Upstream workflows replaced by {WORKFLOW_TARGET}.\n"
        "Published by deploy/mirror-ci/mirror_sync.py.\n"
    )
    # A parentless commit on purpose. The mirror carries no history: each run
    # gets its own immutable ref, so publishing is always a create and never
    # has to overwrite what was there before, and the private development
    # sequence is not published along with the code.
    return git("commit-tree", tree, "-m", message, cwd=root, env=base_env()).strip()


def same_repo(a, b):
    """Compare remote URLs ignoring scheme, credentials, and a trailing .git."""

    def norm(url):
        url = url.strip().rstrip("/")
        url = re.sub(r"^[a-z+]+://", "", url)
        url = re.sub(r"^[^@/]+@", "", url)
        if "/" not in url.split(":", 1)[0]:
            url = url.replace(":", "/", 1)
        if url.endswith(".git"):
            url = url[:-4]
        return url.lower()

    return norm(a) == norm(b)


def mirror_ref_name(root, source, source_commit):
    """Name the mirror ref so every publish is a create, never an overwrite."""
    symbolic = git("rev-parse", "--abbrev-ref", source, cwd=root).strip()
    if symbolic in ("HEAD", source_commit):
        symbolic = "detached"
    # Branch names may not contain the characters git refuses in a ref.
    safe = re.sub(r"[^A-Za-z0-9._/-]", "-", symbolic).strip("-/") or "run"
    return f"ci/{safe}/{source_commit[:12]}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish a tree to the public CI mirror.")
    parser.add_argument(
        "--mirror-url", required=True, help="Push URL of the PUBLIC mirror repository."
    )
    parser.add_argument("--source", default="HEAD", help="Commit-ish to publish (default: HEAD).")
    parser.add_argument(
        "--baseline",
        default=None,
        help=(
            "Commit-ish that is already public. Only files diverging from it are "
            "scanned for secrets. For this fork that is the public upstream main."
        ),
    )
    parser.add_argument(
        "--mirror-branch",
        default=None,
        help="Branch on the mirror (default: ci/<source-branch>/<short-sha>, unique per commit).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and build the mirror commit, then stop without publishing.",
    )
    parser.add_argument(
        "--i-have-reviewed-the-diff",
        action="store_true",
        help="Publish despite secret-scan findings. Only after reading every one of them.",
    )
    args = parser.parse_args(argv)

    root = repo_root(Path.cwd())
    workflow = root / WORKFLOW_SOURCE
    if not workflow.is_file():
        raise SyncError(f"missing {WORKFLOW_SOURCE}; run from a tree that carries it")

    source_commit = git("rev-parse", "--verify", args.source + "^{commit}", cwd=root).strip()
    branch = args.mirror_branch or mirror_ref_name(root, args.source, source_commit)

    # Publishing into the private repository would defeat the whole point, and
    # it is the one mistake no later edit can undo.
    for remote in ("origin", "fork"):
        try:
            configured = git("remote", "get-url", remote, cwd=root).strip()
        except SyncError:
            continue
        if same_repo(configured, args.mirror_url):
            raise SyncError(
                f"--mirror-url points at the {remote} remote ({configured}). "
                "The mirror must be a separate PUBLIC repository."
            )

    print("source commit :", source_commit)
    print("mirror branch :", branch)
    print("mirror url    :", args.mirror_url)

    print("\nscanning the tree that would be published ...")
    findings = scan_tree_for_secrets(root, source_commit, args.baseline)
    if findings:
        print(f"\n!! secret scan found {len(findings)} issue(s):\n", file=sys.stderr)
        for finding in findings:
            print("  - " + finding, file=sys.stderr)
        if not args.i_have_reviewed_the_diff:
            print(
                "\nRefusing to publish. Fix the tree, or re-run with "
                "--i-have-reviewed-the-diff once every finding above is a known "
                "false positive.",
                file=sys.stderr,
            )
            return 2
        print("\n-- override accepted; publishing anyway --", file=sys.stderr)
    else:
        print("secret scan clean.")

    mirror_commit = build_mirror_commit(root, source_commit, workflow)
    print("\nmirror commit :", mirror_commit)
    print("difference from the source tree (workflow substitution only):")
    stat = git("diff", "--stat", source_commit + ".." + mirror_commit, cwd=root).rstrip()
    print(stat or "  (none)")

    if args.dry_run:
        print("\n--dry-run: nothing published.")
        return 0

    print(f"\npublishing {mirror_commit[:12]} -> {branch} ...")
    git("push", args.mirror_url, f"{mirror_commit}:refs/heads/{branch}", cwd=root)
    print("published. Watch the run under the mirror's Actions tab.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SyncError as exc:
        print("error:", exc, file=sys.stderr)
        sys.exit(1)
