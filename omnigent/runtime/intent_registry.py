"""Intent-conflict detection — collisions before merge, not at merge.

The idea is from foremerge (naw103/foremerge, Apache-2.0): parallel agents
working in one repository should learn about a collision from their *intent*
(what files, to what end) before it becomes a code conflict at merge time. FS
already runs this discipline by hand in ``LANES.md`` — one mutating scope, one
owner, overlap means stop-before-edit — and this session was bitten by exactly
the gap it closes when a concurrent agent branch-switched a shared checkout out
from under an active edit. This module makes that discipline programmatic.

An agent declares an :class:`Intent` before starting: an id, an owner, a goal,
and the target path patterns it will mutate. :func:`detect_conflicts` flags any
overlap with other ACTIVE intents — an equal path, a parent/child containment,
or a glob intersection. It is conservative: it surfaces every overlap for the
orchestrator or a human to resolve, and decides nothing on its own. A local
JSONL registry under the omnigent config home records active intents.

Pure logic plus a file-backed registry; it changes no runtime behaviour and is
not wired into any dispatch path. Enforcing intents at agent-launch time is a
later slice.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass
from enum import Enum
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from filelock import FileLock


class IntentStatus(str, Enum):
    """Lifecycle of a declared intent."""

    ACTIVE = "active"
    RELEASED = "released"


@dataclass(frozen=True)
class Intent:
    """One agent's declared intent over a set of target paths.

    :param id: Stable id for this intent (a uuid4 hex by default).
    :param owner: Who holds the intent, e.g. a lane id or session id.
    :param goal: One-line description of what the owner intends to do.
    :param paths: Target path patterns (repo-relative, POSIX; globs allowed),
        e.g. ``("omnigent/spec/parser.py", "tests/spec/**")``.
    :param created_at: Epoch seconds when declared.
    :param status: :class:`IntentStatus`.
    """

    id: str
    owner: str
    goal: str
    paths: tuple[str, ...]
    created_at: int
    status: IntentStatus = IntentStatus.ACTIVE

    def to_payload(self) -> dict[str, Any]:
        d = asdict(self)
        d["paths"] = list(self.paths)
        d["status"] = self.status.value
        return d


@dataclass(frozen=True)
class IntentConflict:
    """An overlap between a candidate intent and an active one."""

    other_id: str
    other_owner: str
    overlaps: tuple[tuple[str, str], ...]  # (candidate_path, other_path) pairs


def new_intent(
    *,
    owner: str,
    goal: str,
    paths: list[str] | tuple[str, ...],
    now: int | None = None,
) -> Intent:
    """Build an :class:`Intent`, normalising its paths.

    :param now: Epoch seconds override for deterministic tests.
    """
    return Intent(
        id=uuid.uuid4().hex,
        owner=owner,
        goal=goal,
        paths=tuple(_normalize(p) for p in paths if str(p).strip()),
        created_at=int(time.time()) if now is None else now,
    )


def _normalize(path: str) -> str:
    """Normalise a path pattern: POSIX separators, no leading ``./``, no
    trailing slash, collapsed ``.`` segments."""
    raw = str(path).strip().replace("\\", "/")
    if not raw:
        # Genuinely empty input is not a target (distinct from the root ".").
        return ""
    p = raw
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    # Collapse "a/./b" and redundant slashes without resolving "..".
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    # A non-empty input that collapses to nothing is the repository root.
    return "/".join(parts) if parts else "."


def _is_prefix(parent: str, child: str) -> bool:
    """Whether *parent* is an ancestor directory of (or equal to) *child*."""
    pp = PurePosixPath(parent).parts
    cp = PurePosixPath(child).parts
    return len(pp) <= len(cp) and cp[: len(pp)] == pp


def paths_overlap(a: str, b: str) -> bool:
    """Whether two path patterns target overlapping files.

    Overlap is any of: equality; a directory-containment relationship (one is a
    parent of the other); or a glob intersection (one pattern matches the
    other's literal path, or a shared concrete prefix collides). Conservative
    by design — false positives (flagging a non-overlap) are safer than misses.

    :param a: First path pattern (already normalised or not).
    :param b: Second path pattern.
    :returns: ``True`` when they may target the same files.
    """
    a, b = _normalize(a), _normalize(b)
    if not a or not b:
        return False
    if a == b:
        return True
    # The repository root targets the whole tree; it overlaps any path.
    if a == "." or b == ".":
        return True
    a_glob = "*" in a or "?" in a or "[" in a
    b_glob = "*" in b or "?" in b or "[" in b
    if not a_glob and not b_glob:
        return _is_prefix(a, b) or _is_prefix(b, a)
    # At least one glob: a match either direction is an overlap.
    if fnmatch(b, a) or fnmatch(a, b):
        return True
    # Compare the concrete prefixes before the first wildcard: if one concrete
    # prefix contains the other, the globs can reach shared files.
    ca, cb = _concrete_prefix(a), _concrete_prefix(b)
    if ca and cb and (_is_prefix(ca, cb) or _is_prefix(cb, ca)):
        return True
    # A recursive ``**`` prefix subsumes anything under its root.
    if a_glob and _double_star_root(a) and _is_prefix(_double_star_root(a), b):
        return True
    if b_glob and _double_star_root(b) and _is_prefix(_double_star_root(b), a):
        return True
    return False


def _concrete_prefix(pattern: str) -> str:
    """The path prefix of *pattern* before its first wildcard segment."""
    parts: list[str] = []
    for seg in PurePosixPath(pattern).parts:
        if "*" in seg or "?" in seg or "[" in seg:
            break
        parts.append(seg)
    return "/".join(parts)


def _double_star_root(pattern: str) -> str:
    """The directory root of a trailing ``/**`` pattern, else ``""``."""
    norm = _normalize(pattern)
    if norm.endswith("/**"):
        return norm[: -len("/**")]
    if norm == "**":
        return ""
    return ""


def detect_conflicts(candidate: Intent, active: list[Intent]) -> list[IntentConflict]:
    """Flag every active intent whose paths overlap the candidate's.

    A candidate never conflicts with itself (same id) or with a released
    intent. Ownership does not exempt: two intents with the same owner still
    surface as a conflict, because the caller may be re-declaring or genuinely
    double-booking.

    :param candidate: The intent being checked.
    :param active: The currently active intents.
    :returns: One :class:`IntentConflict` per overlapping active intent.
    """
    conflicts: list[IntentConflict] = []
    for other in active:
        if other.id == candidate.id or other.status is not IntentStatus.ACTIVE:
            continue
        overlaps = tuple(
            (cp, op) for cp in candidate.paths for op in other.paths if paths_overlap(cp, op)
        )
        if overlaps:
            conflicts.append(
                IntentConflict(other_id=other.id, other_owner=other.owner, overlaps=overlaps)
            )
    return conflicts


def _config_home() -> Path:
    override = os.environ.get("OMNIGENT_CONFIG_HOME")
    return Path(override) if override else Path.home() / ".omnigent"


def default_registry_path() -> Path:
    """Path to the append-only JSONL intent registry."""
    return _config_home() / "intent_registry" / "intents.jsonl"


def _read_all(path: Path) -> list[Intent]:
    if not path.exists():
        return []
    intents: list[Intent] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        intents.append(
            Intent(
                id=d["id"],
                owner=d["owner"],
                goal=d["goal"],
                paths=tuple(d.get("paths", ())),
                created_at=int(d["created_at"]),
                status=IntentStatus(d.get("status", "active")),
            )
        )
    return intents


def _latest_by_id(intents: list[Intent]) -> dict[str, Intent]:
    """Fold an append-only log into the current state per intent id."""
    state: dict[str, Intent] = {}
    for it in intents:
        state[it.id] = it
    return state


def _active_intents_unlocked(path: Path) -> list[Intent]:
    state = _latest_by_id(_read_all(path))
    return [it for it in state.values() if it.status is IntentStatus.ACTIVE]


def _registry_lock(path: Path) -> FileLock:
    """Return the cross-process lock protecting one registry transaction."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(str(path.with_name(f"{path.name}.lock")))


def active_intents(registry_path: Path | None = None) -> list[Intent]:
    """The currently active intents, folding the append-only log."""
    path = registry_path or default_registry_path()
    with _registry_lock(path):
        return _active_intents_unlocked(path)


def _append(intent: Intent, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(intent.to_payload(), sort_keys=True, ensure_ascii=False) + "\n")


def check_intent(candidate: Intent, registry_path: Path | None = None) -> list[IntentConflict]:
    """Check a candidate intent against the active registry, without recording."""
    path = registry_path or default_registry_path()
    with _registry_lock(path):
        return detect_conflicts(candidate, _active_intents_unlocked(path))


def register_intent(
    candidate: Intent, registry_path: Path | None = None
) -> tuple[bool, list[IntentConflict]]:
    """Record a candidate intent iff it does not conflict with active ones.

    :returns: ``(registered, conflicts)``. When ``conflicts`` is non-empty the
        intent is NOT recorded and ``registered`` is ``False`` — the caller
        resolves the collision (the foremerge discipline: block on overlap).
    """
    path = registry_path or default_registry_path()
    with _registry_lock(path):
        conflicts = detect_conflicts(candidate, _active_intents_unlocked(path))
        if conflicts:
            return False, conflicts
        _append(candidate, path)
        return True, []


def release_intent(intent_id: str, registry_path: Path | None = None) -> bool:
    """Mark an intent released so it no longer conflicts. Returns whether found."""
    path = registry_path or default_registry_path()
    with _registry_lock(path):
        state = _latest_by_id(_read_all(path))
        current = state.get(intent_id)
        if current is None or current.status is IntentStatus.RELEASED:
            return False
        released = Intent(
            id=current.id,
            owner=current.owner,
            goal=current.goal,
            paths=current.paths,
            created_at=current.created_at,
            status=IntentStatus.RELEASED,
        )
        _append(released, path)
        return True
