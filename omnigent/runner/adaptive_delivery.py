"""Git effects for admitted delivery Tasks; callers retain leases across uncertainty."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from omnigent.orchestration.adaptive_delivery import contains
from omnigent.runner.delivery_receipt_prep import prepare_artifacts


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
            *arguments,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            f"Git delivery operation refused ({arguments[0]}): {result.stderr[-1000:]}"
        )
    return result.stdout.strip("\r\n")


def workspace_path(packet: dict) -> Path:
    canonical = Path(packet["canonical_workspace"]).resolve(strict=True)
    if packet["role"] in {"promoter", "reconciler"}:
        return canonical
    for key in ("task_id", "graph_id"):
        if not isinstance(packet.get(key), str) or not re.fullmatch(r"[a-f0-9]{32}", packet[key]):
            raise ValueError("Invalid durable delivery identity")
    staging = canonical.parent / (canonical.name + ".familiar-delivery")
    target = staging / packet["graph_id"] / packet["task_id"]
    if target.resolve().is_relative_to(staging) and not staging.is_symlink():
        return target
    raise ValueError("Delivery workspace alias escapes staging root")


def prepare_workspace(packet: dict) -> Path:
    """Called once after global admission, before binding/sending the worker Task."""
    canonical = Path(packet["canonical_workspace"]).resolve(strict=True)
    target = workspace_path(packet)
    if packet["role"] in {"promoter", "reconciler"}:
        return canonical
    if target.exists():
        raise ValueError("Delivery workspace already exists; reconcile, do not replay")
    base = (
        packet.get("integration_base")
        if packet["role"] in {"integrator", "integration_repair"}
        else packet.get("candidate_revision", packet["canonical_base"])
    )
    if not isinstance(base, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", base):
        raise ValueError("Immutable Git revision required")
    if (
        _git(canonical, "rev-parse", "--show-toplevel").replace("\\", "/").casefold()
        != canonical.as_posix().casefold()
    ):
        raise ValueError("Canonical workspace must be a repository root")
    if _git(canonical, "rev-parse", "HEAD") != packet["canonical_base"]:
        raise ValueError("Canonical base changed; replan required")
    _git(canonical, "worktree", "add", "--detach", str(target), base)
    scoped = target / (packet.get("scope") or ".")
    if not scoped.resolve().is_relative_to(target.resolve()):
        raise ValueError("Delivery scope escapes isolated workspace")
    scoped.mkdir(parents=True, exist_ok=True)
    if packet["role"] in {"integrator", "integration_repair"}:
        try:
            _git(
                target,
                "-c",
                "user.name=Familiar Studio",
                "-c",
                "user.email=delivery@familiar.invalid",
                "merge",
                "--no-ff",
                "--no-edit",
                packet["candidate_revision"],
            )
        except ValueError:
            if packet["role"] != "integration_repair" or not _git(
                target, "diff", "--name-only", "--diff-filter=U"
            ):
                raise
    return target


def snapshot(packet: dict) -> dict:
    """Seal owned writer changes, then observe exact revision and declared artifacts."""
    working = workspace_path(packet)
    if not working.is_dir():
        raise ValueError("Delivery workspace is missing")
    revision = _git(working, "rev-parse", "HEAD")
    if packet["role"] == "reconciler":
        if _git(working, "status", "--porcelain"):
            raise ValueError(
                "Canonical workspace is dirty; preserve and reconcile the owner changes"
            )
        return {
            "packet_digest": packet["digest"],
            "revision": revision,
            "clean": True,
            "workspace": str(working),
            "reconciliation": True,
        }
    if packet["role"] in {"reviewer", "qa", "adversary", "synthesizer", "promoter"}:
        if revision != packet["candidate_revision"]:
            raise ValueError("Read-only delivery candidate revision changed")
    if packet["role"] == "integrator":
        for base in (packet["integration_base"], packet["candidate_revision"]):
            _git(working, "merge-base", "--is-ancestor", base, revision)
    changed = set(filter(None, _git(working, "diff", "--name-only", "-z", "HEAD").split("\x00")))
    changed.update(
        filter(
            None, _git(working, "ls-files", "--others", "--exclude-standard", "-z").split("\x00")
        )
    )
    committed: set[str] = set()
    if packet["role"] in {"implementer", "integration_repair"}:
        committed = set(
            filter(
                None,
                _git(working, "diff", "--name-only", "-z", packet["canonical_base"], "HEAD").split(
                    "\x00"
                ),
            )
        )
        if any(
            not any(contains(scope, path) for scope in packet["write_scope"]) for path in committed
        ):
            raise ValueError("Candidate commits changed files outside its owned scope")
    if packet["role"] not in {"implementer", "integration_repair"} and changed:
        raise ValueError("Read-only delivery role mutated its snapshot")
    if any(not any(contains(scope, path) for scope in packet["write_scope"]) for path in changed):
        raise ValueError("Candidate changed files outside its owned scope")
    if packet["role"] in {"implementer", "integration_repair"} and any(
        contains(scope, path)
        for path in changed | committed
        for scope in packet.get("exclusions", [])
    ):
        raise ValueError("Candidate changed an excluded path")
    if changed:
        _git(working, "add", "--all", "--", *sorted(changed))
        _git(
            working,
            "-c",
            "user.name=Familiar Studio",
            "-c",
            "user.email=delivery@familiar.invalid",
            "commit",
            "-m",
            f"Delivery Task {packet['task_id']}",
        )
    if packet["role"] == "integration_repair":
        for base in (packet["integration_base"], packet["candidate_revision"]):
            _git(working, "merge-base", "--is-ancestor", base, "HEAD")
    artifacts = prepare_artifacts(
        [{"path": path} for path in packet["artifact_scope"]], workspace=working
    )
    revision = _git(working, "rev-parse", "HEAD")
    if _git(working, "status", "--porcelain"):
        raise ValueError("Candidate workspace is not clean")
    return {
        "packet_digest": packet["digest"],
        "revision": revision,
        "artifacts": artifacts,
        "clean": True,
        "workspace": str(working),
    }


def promote(packet: dict, revision: str) -> str:
    """Advance an already accepted integration candidate under the canonical lease.

    A failure after the index update is an uncertain effect, never a retry signal.
    The ref CAS cannot silently incorporate a concurrent canonical commit.
    """
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", revision):
        raise ValueError("Exact integrated revision required")
    canonical = Path(packet["canonical_workspace"]).resolve(strict=True)
    expected = packet["canonical_base"]
    if _git(canonical, "rev-parse", "HEAD") != expected or _git(
        canonical, "status", "--porcelain"
    ):
        raise ValueError("Canonical base or working tree changed; integration repair required")
    _git(canonical, "merge-base", "--is-ancestor", expected, revision)
    _git(canonical, "read-tree", "-u", "-m", expected, revision)
    _git(canonical, "update-ref", "HEAD", revision, expected)
    if _git(canonical, "rev-parse", "HEAD") != revision or _git(
        canonical, "status", "--porcelain"
    ):
        raise ValueError("Canonical integration is uncertain; reconcile without replay")
    return revision
