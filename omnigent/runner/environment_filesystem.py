"""Typed filesystem service wrapping legacy OSEnvironment methods.

Translates between the typed ``EnvironmentFilesystem`` protocol
(``FilesystemEntry``, ``FileContent``, ``WriteFileResult``, etc.)
and the opaque ``OpResult`` dicts returned by the existing
``OSEnvironment.read/write/edit/shell`` methods.

See ``designs/SESSION_RESOURCES_API_DESIGN.md`` §Environment
filesystem service.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, ParamSpec

from omnigent.entities.environment_filesystem import (
    DeleteFilesystemResult,
    DirectoryNotEmpty,
    EditFileResult,
    FileContent,
    FilesystemEntry,
    FilesystemPathNotFound,
    InvalidPath,
    PathUnreachable,
    TextEditRequest,
    WriteFileResult,
)
from omnigent.entities.pagination import PagedList
from omnigent.inner._cwd_scan import _DEFAULT_DEPRIORITIZED_DIRS
from omnigent.inner.async_utils import run_sync_on_thread
from omnigent.inner.os_env import (
    _DEFAULT_READ_LIMIT,
    _edit_impl,
    _read_impl,
    _write_impl,
)
from omnigent.inner.sandbox import (
    ReachableRoot,
    contained_realpath,
    containment_prefix,
    is_unconfined,
    reachable_roots,
)

if TYPE_CHECKING:
    from omnigent.inner.os_env import OpResult, OSEnvironment

_MAX_READ_BYTES = 10 * 1024 * 1024  # 10 MiB
# Cap on entries a single search may examine. Distinct from the result
# cap: a query matching little or nothing never fills the results, so
# without this a search from a large directory would walk it entirely.
# Deterministic (count, not wall clock) so the same tree always yields
# the same answer, and sized to match the sandbox cwd scan budget.
_SEARCH_SCAN_BUDGET = 50000
_Params = ParamSpec("_Params")


def _shell_quote(s: str) -> str:
    """Shell-quote a string for safe interpolation.

    :param s: The string to quote.
    :returns: Single-quoted shell-safe string.
    """
    return "'" + s.replace("'", "'\\''") + "'"


def _glob_to_regex(pattern: str) -> str:
    """Translate a VSCode/Cursor-style glob into an anchored regex over a path.

    The returned regex fully matches a forward-slash-separated relative path
    (e.g. ``"src/app/main.ts"``).  The supported syntax mirrors the common
    subset accepted by the VSCode/Cursor "files to include" / "files to
    exclude" boxes:

    - ``*`` matches any run of characters except ``/`` (one path segment).
    - ``**`` matches any run of characters including ``/`` (cross-directory).
    - ``?`` matches a single character except ``/``.
    - ``{a,b,c}`` matches any one of the comma-separated alternatives. The
      alternatives are treated *literally* — use ``"*.{js,ts}"`` rather than
      ``"{*.js,*.ts}"``.
    - A pattern containing no ``/`` matches the *basename* at any depth (an
      implicit ``**/`` prefix), so ``"*.ts"`` matches ``"src/a.ts"``.
    - A pattern ending in ``/`` matches that directory and everything below
      it, so ``"build/"`` is treated as ``"build/**"``.

    Every character outside the supported metacharacters is passed through
    ``re.escape``, so a user-supplied pattern can never inject arbitrary
    regex.  ``**`` expands to ``.*`` and ``*`` to ``[^/]*`` — both linear,
    so the result is not vulnerable to catastrophic backtracking.

    :param pattern: A single glob pattern, already stripped of surrounding
        whitespace, e.g. ``"src/**/*.ts"`` or ``"*.test.ts"``.
    :returns: An anchored regex string (``^...$``) suitable for
        ``re.compile(..., re.IGNORECASE)``.
    """
    # Basename-only patterns match at any depth; trailing-slash patterns
    # match the whole subtree.
    if "/" not in pattern:
        pattern = "**/" + pattern
    elif pattern.endswith("/"):
        pattern = pattern + "**"

    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # "**/" consumes the trailing slash so it can also match zero
                # path segments (e.g. "**/foo" matches a top-level "foo").
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "{":
            close = pattern.find("}", i)
            if close == -1:
                # Unbalanced brace — match it literally.
                out.append(re.escape(c))
                i += 1
            else:
                alts = pattern[i + 1 : close].split(",")
                out.append("(?:" + "|".join(re.escape(a) for a in alts) + ")")
                i = close + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "^" + "".join(out) + "$"


def split_glob_list(raw: str | None) -> list[str]:
    """Split a comma-separated glob list on top-level commas only.

    Commas inside a ``{...}`` brace alternation are preserved, so a value like
    ``"*.{js,ts}, src/**"`` splits into ``["*.{js,ts}", "src/**"]`` rather than
    tearing the brace group apart on its inner comma. Blank entries (e.g. from
    a trailing comma) are dropped and the rest are stripped of surrounding
    whitespace. This is the single layer responsible for parsing/cleaning glob
    lists; downstream consumers receive ready-to-translate patterns.

    :param raw: Raw comma-separated patterns from a query param, e.g.
        ``"*.{js,ts}, src/**"``. ``None`` or an empty string yields an empty
        list (the param is absent / carries no patterns).
    :returns: List of individual non-empty glob patterns.
    """
    if not raw:
        return []
    patterns: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in raw:
        if ch == "{":
            depth += 1
            current.append(ch)
        elif ch == "}":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == "," and depth == 0:
            patterns.append("".join(current))
            current = []
        else:
            current.append(ch)
    patterns.append("".join(current))
    return [p.strip() for p in patterns if p.strip()]


async def _run_os_env_async(
    method: Callable[_Params, Awaitable[OpResult]],
    *args: _Params.args,
    **kwargs: _Params.kwargs,
) -> OpResult:
    """Call an OSEnvironment async method.

    The OSEnvironment protocol uses ``OpResult = dict[str, Any]``
    for all return types. ``Any`` is intentional here — the helper
    wraps methods with varying signatures and the dict values are
    heterogeneous.

    :param method: The async OSEnvironment method.
    :param args: Positional arguments.
    :param kwargs: Keyword arguments.
    :returns: The OpResult dict.
    """
    return await method(*args, **kwargs)


async def _run_impl_direct(
    fn: Callable[..., OpResult],  # type: ignore[explicit-any]
    *args: object,
) -> OpResult:
    """Run an ``os_env`` implementation in-process, in the helper's shape.

    Used for paths admitted only because the environment is unconfined, where
    there is no sandbox to route around. The helper subprocess reports
    failures as ``{"error": ...}``; calling the implementation directly would
    instead raise, turning an ordinary permission denial (writing under
    ``/etc`` as a non-root user) into a 500. Mapping it here keeps both
    routes indistinguishable to callers.

    :param fn: The implementation to run.
    :param args: Positional arguments for it.
    :returns: The result dict, or ``{"error": ...}`` on an OS-level failure.
    """
    try:
        return await run_sync_on_thread(fn, *args)
    except OSError as exc:
        return {"error": str(exc)}


def _list_dir_impl(directory: Path) -> list[dict[str, object]]:
    """List one directory without crossing a shell boundary.

    Windows' caller-process backend may use the System32 WSL ``bash.exe`` as
    its interactive shell. Native drive and UNC paths cannot be passed through
    that shell losslessly, while the Windows Job Object backend provides no
    filesystem isolation to preserve by doing so. The filesystem service has
    already resolved and authorized *directory* before this helper runs.
    """

    entries: list[dict[str, object]] = []
    for name in sorted(os.listdir(directory)):
        path = directory / name
        try:
            info = path.stat()
            entry_type = "d" if path.is_dir() else "f"
            entries.append(
                {
                    "n": name,
                    "s": info.st_size if entry_type == "f" else None,
                    "m": int(info.st_mtime),
                    "t": entry_type,
                }
            )
        except OSError:
            try:
                info = path.lstat()
                entries.append({"n": name, "s": None, "m": int(info.st_mtime), "t": "f"})
            except OSError:
                pass
    return entries


def _search_files_impl(
    start: Path,
    query: str,
    include_regexes: Sequence[str],
    exclude_regexes: Sequence[str],
    limit: int,
    budget: int,
) -> tuple[list[dict[str, object]], bool]:
    """Run the bounded filesystem search directly on an authorized path."""

    include = [re.compile(pattern, re.IGNORECASE) for pattern in include_regexes]
    exclude = [re.compile(pattern, re.IGNORECASE) for pattern in exclude_regexes]
    deprioritized = set(_DEFAULT_DEPRIORITIZED_DIRS)
    results: list[dict[str, object]] = []
    scanned = 0
    truncated = False
    start_string = str(start)

    for dirpath, dirnames, filenames in os.walk(start_string):
        kept: list[str] = []
        for dirname in sorted(dirnames):
            relative_dir = os.path.relpath(os.path.join(dirpath, dirname), start_string).replace(
                os.sep, "/"
            )
            if any(pattern.match(relative_dir) for pattern in exclude):
                continue
            kept.append(dirname)
        kept.sort(key=lambda dirname: dirname in deprioritized)
        dirnames[:] = kept
        scanned += len(kept)

        for filename in sorted(filenames):
            scanned += 1
            if scanned >= budget:
                truncated = True
                break
            full = os.path.join(dirpath, filename)
            relative = os.path.relpath(full, start_string).replace(os.sep, "/")
            if exclude and any(pattern.match(relative) for pattern in exclude):
                continue
            if include and not any(pattern.match(relative) for pattern in include):
                continue
            if query not in filename.lower() and query not in relative.lower():
                continue
            try:
                info = os.stat(full)
                results.append(
                    {
                        "n": filename,
                        "p": relative,
                        "s": info.st_size,
                        "m": int(info.st_mtime),
                    }
                )
            except OSError:
                results.append({"n": filename, "p": relative, "s": None, "m": None})
            if len(results) >= limit:
                break
        if truncated or len(results) >= limit:
            break

    return results, truncated


def _stat_path_impl(path: Path, *, follow_symlinks: bool = True) -> dict[str, object]:
    """Return the metadata shape used by the shell stat helper."""

    info = path.stat() if follow_symlinks else path.lstat()
    return {
        "s": info.st_size,
        "m": int(info.st_mtime),
        "d": stat.S_ISDIR(info.st_mode),
        "l": stat.S_ISLNK(info.st_mode),
    }


def _delete_path_impl(path: Path, *, is_dir: bool, recursive: bool) -> None:
    """Delete one already-authorized native path without invoking a shell."""

    if path.is_symlink() or not is_dir:
        path.unlink()
    elif recursive:
        shutil.rmtree(path)
    else:
        path.rmdir()


def _delete_entry_type(
    *,
    is_dir: bool,
    is_symlink: bool,
) -> Literal["file", "directory", "symlink"]:
    """Classify the lstat identity of an entry before it is deleted."""

    if is_symlink:
        return "symlink"
    if is_dir:
        return "directory"
    return "file"


def _validate_path(relative_path: str) -> str:
    """Validate and normalize a relative path.

    Rejects NUL bytes, absolute paths, and traversal attempts.

    :param relative_path: Client-supplied path string.
    :returns: Normalized relative path.
    :raises InvalidPath: On validation failure.
    """
    if "\x00" in relative_path:
        raise InvalidPath("Path contains NUL bytes")
    normalized = os.path.normpath(relative_path)
    if os.path.isabs(normalized):
        raise InvalidPath("Absolute paths are not allowed")
    if normalized.startswith(".."):
        raise InvalidPath("Path traversal is not allowed")
    if normalized == ".":
        return ""
    return normalized


def is_absolute_request(path: str) -> bool:
    """Whether a client-supplied path names an absolute location.

    The filesystem routes accept either a workspace-relative path (the
    historical contract) or an absolute one. Native platform semantics are
    required here: POSIX starts at ``/`` while Windows also has drive-rooted
    and UNC paths. Drive-relative ``C:foo`` remains relative.
    ``~`` is deliberately NOT expanded here: the environment metadata
    already reports ``home``, so the caller expands it and sends a real
    path rather than relying on whose home the runner would guess.

    :param path: Client-supplied path string, e.g. ``"src/app.py"`` or
        ``"/etc/hosts"``.
    :returns: ``True`` for absolute paths.
    """
    normalized = os.path.normpath(path)
    if os.name != "nt":
        return os.path.isabs(normalized)
    # ``\foo`` is rooted on whichever drive happens to be current, but is not
    # a fully-qualified location. Treating it as absolute makes authorization
    # inconsistent: its lexical anchor is ``\`` while realpath expands it to
    # a drive-rooted path. Windows absolute requests must carry a drive or UNC
    # share explicitly; drive-relative ``C:foo`` remains relative as well.
    drive, _tail = os.path.splitdrive(normalized)
    return bool(drive) and os.path.isabs(normalized)


def resolve_browse_target(
    absolute_path: str,
    roots: Sequence[ReachableRoot],
    *,
    unconfined: bool,
    need_write: bool = False,
) -> Path:
    """Resolve an absolute browse target and authorize it.

    Authorization has two tiers, mirroring what the environment can
    actually do:

    - A path inside one of *roots* is reachable by the environment's own
      file tools, so browsing it is exactly as permitted as the agent
      reading it.
    - When *unconfined* (``sandbox.type: none``), no OS-level sandbox is
      applied and the environment's shell already reads *and writes*
      anything the runner can, so neither browsing nor editing there grants
      reach that was being withheld. The caller has additionally cleared the
      same permission level that grants shell access. Confined environments
      get no such widening — their grants are the whole story, and a read
      grant still never admits a write.

    :param absolute_path: Absolute path supplied by the caller.
    :param roots: Grants from :func:`omnigent.inner.sandbox.reachable_roots`.
    :param unconfined: Result of :func:`omnigent.inner.sandbox.is_unconfined`.
    :param need_write: ``True`` for mutating operations, which read grants
        do not admit.
    :returns: The resolved absolute path.
    :raises InvalidPath: On a malformed path.
    :raises PathUnreachable: When no grant covers it and the environment
        is confined.
    """
    if "\x00" in absolute_path:
        raise InvalidPath("Path contains NUL bytes")
    if not is_absolute_request(absolute_path):
        raise InvalidPath("An absolute path is required")
    # An unconfined environment's reach IS the filesystem root — stating it as
    # a root keeps every return below a containment check, rather than having
    # one branch hand back an unchecked path. On Windows the root must come
    # from the requested path itself (``C:\`` or a UNC share), not POSIX ``/``.
    target_anchor = Path(absolute_path).anchor
    if not target_anchor:
        raise InvalidPath("An absolute path with a filesystem anchor is required")
    allowed = (
        [
            *roots,
            ReachableRoot(
                path=Path(target_anchor),
                access="write",
                origin="unconfined",
                kind="tree",
            ),
        ]
        if unconfined
        else roots
    )
    for root in allowed:
        if need_write and root.access != "write":
            continue
        # Resolution happens inside the check, so a ".." segment or symlink
        # cannot aim the final path out of the grant that admitted it.
        contained = contained_realpath(absolute_path, root.prefix)
        if contained is None:
            continue
        # A file grant covers exactly one path, not a subtree beneath it.
        if root.kind == "tree" or os.path.normcase(contained) == os.path.normcase(str(root.path)):
            return Path(contained)
    raise PathUnreachable(
        f"Path {absolute_path!r} is outside this session's reach",
        [str(root.path) for root in roots],
    )


def _entry_from_stat(
    _root: Path,
    full_path: Path,
    relative: str,
) -> FilesystemEntry:
    """Build a FilesystemEntry from a real filesystem path.

    :param root: Environment root directory.
    :param full_path: Absolute path to the entry.
    :param relative: Path relative to root.
    :returns: The filesystem entry.
    """
    try:
        st = full_path.stat()
    except OSError:
        return FilesystemEntry(
            id=relative or full_path.name,
            name=full_path.name,
            path=relative,
            type="other",
        )

    if stat.S_ISDIR(st.st_mode):
        entry_type: Literal["file", "directory", "symlink", "other"] = "directory"
        size = None
    elif stat.S_ISLNK(st.st_mode):
        entry_type = "symlink"
        size = st.st_size
    elif stat.S_ISREG(st.st_mode):
        entry_type = "file"
        size = st.st_size
    else:
        entry_type = "other"
        size = None

    return FilesystemEntry(
        id=relative or full_path.name,
        name=full_path.name,
        path=relative,
        type=entry_type,
        bytes=size,
        modified_at=int(st.st_mtime),
    )


class CallerProcessFilesystem:
    """Filesystem service backed by the caller-process OSEnvironment.

    Routes read/write/edit through the OSEnvironment's methods so
    sandbox policies (bwrap, seatbelt) are enforced by the helper
    subprocess. Directory listing, search, stat, and delete use
    ``os_env.shell()`` for the same reason on POSIX. On Windows these
    service-owned operations run natively after the same path authorization:
    the Job Object backend provides process containment but no filesystem
    isolation, while routing native drive/UNC paths through WSL would corrupt
    them. The ``_root`` path also anchors traversal and reach checks.

    :param os_env: The backing OSEnvironment instance.
    """

    def __init__(self, os_env: OSEnvironment) -> None:
        self._os_env = os_env
        self._root = Path(os_env.cwd).resolve()
        self._root_prefix = containment_prefix(self._root)
        policy = getattr(os_env, "sandbox", None)
        if policy is None:
            # Backends that carry no resolved policy keep the historical
            # cwd-only confinement rather than inheriting a wider default.
            self._roots: list[ReachableRoot] = [
                ReachableRoot(path=self._root, access="write", origin="cwd", kind="tree")
            ]
            self._unconfined = False
        else:
            self._roots = reachable_roots(self._root, policy)
            self._unconfined = is_unconfined(policy)

    @property
    def reach(self) -> tuple[list[ReachableRoot], bool]:
        """The grants this environment can reach, and whether it is unconfined.

        :returns: ``(roots, unconfined)`` for advertising reach to callers.
        """
        return self._roots, self._unconfined

    def _resolve(self, path: str, *, need_write: bool = False) -> Path:
        """Resolve a client-supplied path to an absolute path.

        Relative paths keep the historical contract: normalized, traversal
        rejected, and confined under the environment root. Absolute paths
        take the browse-authorization route instead.

        :param path: Relative path within the environment, or an absolute
            path elsewhere on the filesystem.
        :param need_write: ``True`` for mutating operations.
        :returns: Resolved absolute path.
        :raises InvalidPath: If a relative path escapes the root.
        :raises PathUnreachable: If an absolute path is out of reach.
        """
        if self._absolute(path):
            return resolve_browse_target(
                path, self._roots, unconfined=self._unconfined, need_write=need_write
            )
        validated = _validate_path(path)
        if not validated:
            return self._root
        # `_validate_path` rejects absolute paths and "..", but that is a check
        # on the string; this re-checks the RESOLVED path, which is what stops
        # an in-workspace symlink pointing outward.
        contained = contained_realpath(os.path.join(str(self._root), validated), self._root_prefix)
        if contained is None:
            raise InvalidPath(f"Path {path!r} escapes the environment root")
        return Path(contained)

    def _absolute(self, path: str) -> bool:
        """Whether this request should be handled as an absolute path.

        Absolute paths take the browse-authorization route, which admits
        them only when a declared grant covers them or the environment is
        unconfined. WHO may ask is the server's decision, not this
        process's: it gates absolute paths on session ownership before
        proxying (see ``_browse_level`` in the resources routes). The
        runner cannot see the caller's identity, so it does not try to.

        :param path: Client-supplied path.
        :returns: ``True`` to take the absolute-path route.
        """
        return is_absolute_request(path)

    def _within_grants(self, resolved: Path, *, need_write: bool = False) -> bool:
        """Whether a grant covers this path *for the access being requested*.

        Grants are what the environment's own file tools can reach, so a
        path a grant covers can be served through the helper. A path no
        grant covers was admitted only because the environment is
        unconfined, and must not be routed through the helper's guard.

        *need_write* matters because the two are not the same set: a write
        landing inside a READ grant is not something the helper will do, so
        routing it there would deny a write that an unconfined environment
        is otherwise allowed to make (its shell can already do it).

        :param resolved: Fully-resolved absolute path.
        :param need_write: ``True`` when the caller intends to mutate.
        :returns: ``True`` when a grant admits that access.
        """
        return any(
            root.contains(resolved)
            for root in self._roots
            if not need_write or root.access == "write"
        )

    def _entry_path(self, full: Path) -> str:
        """Path to report on a returned entry.

        Relative to the environment root for anything inside it (the
        historical shape), absolute otherwise — a path outside the root has
        no meaningful relative form, and ``relative_to`` would raise.

        :param full: Resolved absolute path.
        :returns: The entry's reported path.
        """
        try:
            return str(full.relative_to(self._root))
        except ValueError:
            return str(full)

    def _write_route(self, path: str) -> tuple[str, Path | None]:
        """Resolve a mutating op's target and decide how to reach it.

        :param path: Client-supplied path.
        :returns: ``(target, direct)``. ``target`` is the string to hand the
            sandboxed helper; ``direct`` is set instead when the path was
            admitted only because the environment is unconfined, in which
            case there is no sandbox to route around and the op runs
            in-process against that resolved path.
        :raises InvalidPath: On a malformed relative path.
        :raises PathUnreachable: When no grant covers an absolute path and
            the environment is confined.
        """
        if not self._absolute(path):
            return _validate_path(path), None
        resolved = self._resolve(path, need_write=True)
        if self._within_grants(resolved, need_write=True):
            return str(resolved), None
        return str(resolved), resolved

    def _delete_target(self, path: str) -> Path:
        """Authorize deletion while preserving the final directory entry.

        Ordinary write authorization resolves the complete path so a symlink
        cannot redirect a write outside its grant. Deletion has a different
        identity contract: unlinking a final symlink must remove the link, not
        follow it to its target. Resolve the parent to stop intermediate-link
        escapes, then authorize the unchanged final name against writable
        grants. An unconfined environment may delete outside those grants,
        matching its shell authority.

        :param path: Relative or fully-qualified client path.
        :returns: Canonical parent plus the lexical final component.
        :raises InvalidPath: For malformed paths or protected roots.
        :raises PathUnreachable: When a confined environment has no writable
            grant covering the directory entry being deleted.
        """
        absolute_request = self._absolute(path)
        if absolute_request:
            if "\x00" in path:
                raise InvalidPath("Path contains NUL bytes")
            lexical = Path(os.path.abspath(path))
        else:
            validated = _validate_path(path)
            if not validated:
                raise InvalidPath("Cannot delete the environment root")
            lexical = self._root / validated

        normalized = os.path.normcase(os.path.normpath(str(lexical)))
        anchor = os.path.normcase(os.path.normpath(lexical.anchor))
        if anchor and normalized == anchor:
            raise InvalidPath("Cannot delete a filesystem root")

        # Resolve every component that can redirect traversal while leaving
        # the final component untouched. This both rejects ``dir-link/file``
        # escapes and permits unlinking a final symlink without authorizing its
        # target as though the target itself were being deleted.
        parent = Path(os.path.realpath(str(lexical.parent)))
        identity = parent / lexical.name
        same_environment_root = os.path.normcase(
            os.path.normpath(str(identity))
        ) == os.path.normcase(os.path.normpath(str(self._root)))
        if same_environment_root:
            raise InvalidPath("Cannot delete the environment root")

        identity_probe = containment_prefix(identity)
        if not absolute_request and not os.path.normcase(identity_probe).startswith(
            os.path.normcase(self._root_prefix)
        ):
            raise InvalidPath(f"Path {path!r} escapes the environment root")
        if (
            absolute_request
            and not self._unconfined
            and not self._within_grants(identity, need_write=True)
        ):
            raise PathUnreachable(
                f"Path {path!r} is outside this session's writable reach",
                [str(root.path) for root in self._roots if root.access == "write"],
            )

        try:
            # Windows has multiple spellings for the same directory
            # (extended-length and short-name aliases among them). Compare the
            # already-authorized directory entries without following a final
            # symlink, so aliases of the protected root are rejected while a
            # distinct symlink entry may still be safely unlinked.
            same_environment_root = os.path.samestat(
                os.lstat(identity),
                os.lstat(self._root),
            )
        except OSError:
            # A missing target is handled by the operation itself. This is
            # also what permits deletion of a dangling final symlink.
            same_environment_root = False
        if same_environment_root:
            raise InvalidPath("Cannot delete the environment root")
        return identity

    def _target(self, path: str) -> tuple[str, str]:
        """Path to hand the helper, plus the prefix for returned entry paths.

        For a relative request the helper is given the validated relative
        path (it runs with cwd at the environment root) and entries are
        reported under that same prefix, unchanged. For an absolute request
        the helper is given the resolved absolute path and entries are
        reported relative to it — the response envelope carries the base.

        :param path: Client-supplied path.
        :returns: ``(target, prefix)``.
        """
        if self._absolute(path):
            return str(self._resolve(path)), ""
        validated = _validate_path(path) if path else ""
        return validated or ".", validated

    async def list_dir(
        self,
        path: str = "",
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
    ) -> PagedList[FilesystemEntry]:
        """List directory contents via the sandboxed helper.

        Uses ``os_env.shell()`` to run a Python script inside the sandbox so
        access control is enforced.  The script uses ``os.lstat()`` (does not
        follow symlinks) for size/mtime and ``os.path.isdir()`` (follows
        symlinks but returns ``False`` for broken ones) for type classification.
        Per-entry ``OSError`` is silently skipped so a single inaccessible
        entry (e.g. a broken Bazel symlink in a large monorepo) does not cause
        the entire listing to fail.

        :param path: Relative directory path. Empty string or
            ``"."`` for the root.
        :param limit: Maximum entries to return.
        :param after: Cursor entry id for forward pagination.
        :param before: Cursor entry id for backward pagination.
        :param order: Sort order, ``"asc"`` or ``"desc"``.
        :returns: Paginated list of filesystem entries.
        :raises FilesystemPathNotFound: If the directory does not
            exist.
        """
        import json as _json

        from omnigent.entities.pagination import paginate_in_memory

        target, prefix = self._target(path)

        # Shell-quote the generated script; target is embedded via json.dumps.
        # Per-entry try/except handles broken symlinks.
        if os.name == "nt":
            try:
                raw = await run_sync_on_thread(_list_dir_impl, self._resolve(path))
            except OSError as exc:
                raise FilesystemPathNotFound(
                    f"Directory {path!r} not found or not accessible"
                ) from exc
        else:
            _script = "\n".join(
                [
                    "import os, json",
                    f"d = {_json.dumps(target)}",
                    "es = []",
                    "for e in sorted(os.listdir(d)):",
                    "    p = os.path.join(d, e)",
                    "    try:",
                    "        st = os.stat(p)",
                    "        t = 'd' if os.path.isdir(p) else 'f'",
                    "        es.append({'n': e, 's': st.st_size if t == 'f' else None,",
                    "            'm': int(st.st_mtime), 't': t})",
                    "    except OSError:",
                    "        try:",
                    "            ls = os.lstat(p)",
                    "            es.append({'n': e, 's': None, 'm': int(ls.st_mtime), 't': 'f'})",
                    "        except OSError:",
                    "            pass",
                    "print(json.dumps(es))",
                ]
            )
            result = await _run_os_env_async(
                self._os_env.shell,
                f"python3 -c {_shell_quote(_script)}",
            )
            if "error" in result:
                raise FilesystemPathNotFound(f"Directory {path!r} not found or not accessible")
            try:
                raw = _json.loads(result.get("stdout", "[]"))
            except _json.JSONDecodeError:
                raw = []

        entries: list[FilesystemEntry] = []
        for item in raw:
            name = item["n"]
            rel = os.path.join(prefix, name) if prefix else name
            if os.name == "nt":
                rel = rel.replace(os.sep, "/")
            entry_type: Literal["file", "directory"] = "directory" if item["t"] == "d" else "file"
            entries.append(
                FilesystemEntry(
                    id=rel,
                    name=name,
                    path=rel,
                    type=entry_type,
                    bytes=item["s"] if entry_type == "file" else None,
                    modified_at=item["m"],
                )
            )

        return paginate_in_memory(
            entries,
            id_fn=lambda e: e.id,
            limit=limit,
            after=after,
            before=before,
            order=order,
        )

    async def search_files(
        self,
        query: str,
        *,
        path: str = "",
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        limit: int = 500,
    ) -> tuple[list[FilesystemEntry], bool]:
        """Search for files recursively by name/path substring and glob filters.

        Walks the full directory tree via ``os.walk()`` inside the sandbox and
        returns files that satisfy all of the supplied filters:

        - ``exclude`` (highest priority): the file is dropped if its path
          matches any exclude glob. Excluded subtrees are pruned from the
          walk where possible, so a pattern like ``"**/node_modules"`` avoids
          descending into those directories.
        - ``include``: when non-empty, the file is kept only if its path
          matches at least one include glob.
        - ``query``: when non-empty, the file's name or relative path must
          contain ``query`` (case-insensitive substring match).

        Glob patterns use the VSCode/Cursor subset documented on
        :func:`_glob_to_regex` and are matched case-insensitively. Only files
        (not directories) are returned, capped at ``limit`` entries.

        A non-empty ``query`` is required: a whitespace-only query would match
        every file, so the method returns an empty list instead of walking the
        whole tree. ``include`` / ``exclude`` only narrow the query's results.

        :param query: Case-insensitive substring to match against filename
            and relative path, e.g. ``"test.md"``. Whitespace-only strings
            return an empty list immediately without walking the tree.
        :param include: Pre-split, non-blank glob patterns scoping which files
            are returned, e.g. ``["*.ts", "src/**"]``. ``None`` or empty means
            no include filter. Parse query strings with :func:`split_glob_list`
            before calling — this method does not re-split or strip.
        :param exclude: Pre-split, non-blank glob patterns for files to drop,
            e.g. ``["**/node_modules", "*.test.ts"]``. ``None`` or empty means
            no exclude filter.
        :param limit: Maximum number of results to return, e.g. ``500``.
        :returns: Flat list of matching filesystem entries, sorted by path (ascending).
        :raises FilesystemPathNotFound: If the root directory is not accessible.
        """
        import json as _json

        q = query.strip().lower()
        if not q:
            # A query is required; a whitespace-only query would match every
            # file, so return nothing instead of walking the whole tree.
            return [], False

        start, _prefix = self._target(path)

        include_regexes = [_glob_to_regex(p) for p in (include or [])]
        exclude_regexes = [_glob_to_regex(p) for p in (exclude or [])]

        # All caller-derived values (q and the pre-translated regexes) are
        # embedded via json.dumps so they become valid Python literals and
        # cannot inject code; the whole script is shell-quoted below.
        if os.name == "nt":
            try:
                raw_results, truncated = await run_sync_on_thread(
                    _search_files_impl,
                    self._resolve(path),
                    q,
                    include_regexes,
                    exclude_regexes,
                    limit,
                    _SEARCH_SCAN_BUDGET,
                )
            except OSError as exc:
                raise FilesystemPathNotFound(f"Root directory not accessible: {exc}") from exc
        else:
            _script = "\n".join(
                [
                    "import os, json, re",
                    f"q = {_json.dumps(q)}",
                    f"limit = {limit}",
                    f"start = {_json.dumps(start)}",
                    f"budget = {_SEARCH_SCAN_BUDGET}",
                    f"depri = set({_json.dumps(list(_DEFAULT_DEPRIORITIZED_DIRS))})",
                    (
                        "inc = [re.compile(p, re.IGNORECASE) for p in "
                        f"{_json.dumps(include_regexes)}]"
                    ),
                    (
                        "exc = [re.compile(p, re.IGNORECASE) for p in "
                        f"{_json.dumps(exclude_regexes)}]"
                    ),
                    "results = []",
                    "scanned = 0",
                    "truncated = False",
                    "for dirpath, dirnames, filenames in os.walk(start):",
                    "    # Prune excluded subtrees (e.g. node_modules) from the walk.",
                    "    kept = []",
                    "    for d in sorted(dirnames):",
                    "        dp = os.path.relpath(os.path.join(dirpath, d), start)",
                    "        if any(r.match(dp) for r in exc):",
                    "            continue",
                    "        kept.append(d)",
                    "    # Spend the scan budget on the real tree first: dependency and",
                    "    # cache dirs are walked last, and are what a capped scan drops.",
                    "    kept.sort(key=lambda d: d in depri)",
                    "    dirnames[:] = kept",
                    "    scanned += len(kept)",
                    "    for fname in sorted(filenames):",
                    "        # A query matching little or nothing never trips the result",
                    "        # cap, so the walk needs its own bound. Counted per entry:",
                    "        # per-directory would let one huge directory overshoot it.",
                    "        scanned += 1",
                    "        if scanned >= budget:",
                    "            truncated = True",
                    "            break",
                    "        full = os.path.join(dirpath, fname)",
                    "        p = os.path.relpath(full, start)",
                    "        if exc and any(r.match(p) for r in exc):",
                    "            continue",
                    "        if inc and not any(r.match(p) for r in inc):",
                    "            continue",
                    "        if q not in fname.lower() and q not in p.lower():",
                    "            continue",
                    "        try:",
                    "            # stat the FULL path: p is relative to `start`, but the",
                    "            # helper's cwd is the workspace root, so stat(p) would",
                    "            # miss -- or worse, stat a same-named workspace file.",
                    "            st = os.stat(full)",
                    "            results.append({'n': fname, 'p': p, 's': st.st_size,",
                    "                'm': int(st.st_mtime)})",
                    "        except OSError:",
                    "            results.append({'n': fname, 'p': p, 's': None, 'm': None})",
                    "        if len(results) >= limit:",
                    "            break",
                    "    if truncated or len(results) >= limit:",
                    "        break",
                    "print(json.dumps({'r': results, 't': truncated}))",
                ]
            )
            result = await _run_os_env_async(
                self._os_env.shell,
                f"python3 -c {_shell_quote(_script)}",
            )
            if "error" in result:
                raise FilesystemPathNotFound(f"Root directory not accessible: {result['error']}")
            stdout = result.get("stdout", "")
            try:
                payload = _json.loads(stdout)
            except _json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"search_files: unexpected output from sandbox script: {stdout!r}"
                ) from exc
            raw_results = payload.get("r", [])
            truncated = bool(payload.get("t"))

        entries: list[FilesystemEntry] = []
        for item in raw_results:
            entries.append(
                FilesystemEntry(
                    id=item["p"],
                    name=item["n"],
                    path=item["p"],
                    type="file",
                    bytes=item["s"],
                    modified_at=item["m"],
                )
            )
        entries.sort(key=lambda e: e.path)
        return entries, truncated

    async def read(
        self,
        path: str,
        *,
        max_bytes: int | None = None,
        limit: int | None = _DEFAULT_READ_LIMIT,
    ) -> FileContent:
        """Read file content via the sandboxed helper.

        Uses ``os_env.read()`` so the sandbox enforces read access.

        :param path: Relative file path.
        :param max_bytes: Maximum bytes to read. Defaults to
            ``_MAX_READ_BYTES`` (10 MiB).
        :param limit: Maximum number of lines to return.  Defaults to
            ``_DEFAULT_READ_LIMIT`` (2 000 lines) — appropriate for agent
            tool calls.  Pass ``None`` for no line cap (e.g. the diff
            endpoint needs the full file to render a correct before/after
            view).
        :returns: The file content.
        :raises FilesystemPathNotFound: If the file does not exist.
        :raises FileTooLarge: If the file exceeds the size limit.
        """
        byte_cap = max_bytes or _MAX_READ_BYTES

        if self._absolute(path):
            resolved = self._resolve(path)
            if self._within_grants(resolved):
                target = str(resolved)
            else:
                # Only reachable when the environment is unconfined —
                # ``_resolve`` rejects out-of-grant paths otherwise — so there
                # is no sandbox to route around. Runs the same implementation
                # the helper would, minus the file-tool cwd guard, which is an
                # agent-tool policy rather than a browsing boundary.
                direct = await _run_impl_direct(_read_impl, resolved, 1, limit, byte_cap)
                return self._file_content(path, direct, byte_cap)
        else:
            target = _validate_path(path) if path else ""
            if not target:
                raise InvalidPath("Cannot read the environment root")

        result = await _run_os_env_async(
            self._os_env.read,
            target,
            limit=limit,
            # Inline binary content up to the byte cap so it can be served to
            # the viewer / download. (The agent read path omits this and gets a
            # descriptor only — see ``_read_impl``.)
            max_binary_bytes=byte_cap,
        )
        return self._file_content(path, result, byte_cap)

    def _file_content(self, path: str, result: OpResult, byte_cap: int) -> FileContent:
        """Convert a read result into typed content.

        Shared by both read routes — through the helper for paths the
        environment's file tools can reach, and in-process for unconfined
        browsing — so encoding and truncation behave identically either way.

        :param path: Path as requested, echoed onto the result.
        :param result: Raw result from the read implementation.
        :param byte_cap: Maximum bytes to return.
        :returns: The file content.
        :raises FilesystemPathNotFound: If the read reported an error.
        """
        if "error" in result:
            raise FilesystemPathNotFound(f"Path {path!r} not found")

        # Binary files come back base64-encoded with encoding="base64", already
        # capped to ``byte_cap`` by the helper, which also reports truncation.
        if result.get("encoding") == "base64":
            data = base64.b64decode(result.get("content", ""))
            return FileContent(
                path=path,
                data=data,
                bytes=len(data),
                encoding=None,
                truncated=bool(result.get("truncated")),
            )

        content_str = result.get("content", "")
        data = content_str.encode("utf-8")

        byte_truncated = len(data) > byte_cap
        if byte_truncated:
            # Truncate on a valid UTF-8 boundary: a naive ``data[:byte_cap]``
            # can split a multi-byte codepoint, leaving invalid UTF-8 that
            # raises ``UnicodeDecodeError`` (500) when the API response path
            # later decodes it. Dropping the partial trailing codepoint keeps
            # ``data`` decodable.
            data = data[:byte_cap].decode("utf-8", "ignore").encode("utf-8")

        # Also flag truncation when the line cap was hit.
        returned_lines = result.get("returned_lines")
        total_lines = result.get("total_lines")
        line_truncated = (
            returned_lines is not None and total_lines is not None and returned_lines < total_lines
        )

        return FileContent(
            path=path,
            data=data,
            bytes=len(data),
            encoding="utf-8",
            truncated=byte_truncated or line_truncated,
        )

    async def write(
        self,
        path: str,
        content: bytes,
        *,
        create_parents: bool = True,  # noqa: ARG002
    ) -> WriteFileResult:
        """Write/replace a file via the sandboxed helper.

        Uses ``os_env.write()`` so the sandbox enforces write access.
        The ``create_parents`` param is accepted for API compat but
        the OSEnvironment.write() always creates parents.

        :param path: Relative file path.
        :param content: Bytes to write.
        :param create_parents: Accepted for API compat; OSEnvironment
            always creates parents.
        :returns: Write result with change tracking.
        """
        target, direct = self._write_route(path)
        content_str = content.decode("utf-8")

        if direct is not None:
            result = await _run_impl_direct(_write_impl, direct, content_str)
        else:
            result = await _run_os_env_async(self._os_env.write, target, content_str)
        if "error" in result:
            raise FilesystemPathNotFound(result.get("error", f"Write failed for {path!r}"))

        created = result.get("created", False)
        bytes_written = result.get("bytes_written", len(content))

        full = self._resolve(path, need_write=True)
        entry = _entry_from_stat(self._root, full, self._entry_path(full))
        return WriteFileResult(
            operation="write",
            path=path,
            created=created,
            bytes_written=bytes_written,
            entry=entry,
        )

    async def stat(self, path: str) -> FilesystemEntry:
        """Return metadata for a single path via the sandboxed helper.

        :param path: Relative path within the environment.
        :returns: The filesystem entry.
        :raises FilesystemPathNotFound: If the path does not exist.
        """
        import json as _json

        full = self._resolve(path)
        if self._absolute(path):
            reported = self._entry_path(full)
            target = str(full)
        else:
            reported = _validate_path(path) if path else ""
            target = reported or "."
        # Embed the path as a Python literal via json.dumps and shell-quote
        # the entire script (matching list_dir/search_files). This keeps the
        # caller-controlled path out of any shell-interpreted context: it never
        # reaches the shell as bare text, so $(...), backticks, and $var in the
        # path cannot be expanded.
        if os.name == "nt":
            try:
                info = await run_sync_on_thread(_stat_path_impl, full)
            except OSError as exc:
                raise FilesystemPathNotFound(f"Path {path!r} not found") from exc
        else:
            _script = "\n".join(
                [
                    "import os, json, stat as S",
                    f"p = {_json.dumps(target)}",
                    "s = os.stat(p)",
                    "print(json.dumps({'s': s.st_size, 'm': int(s.st_mtime),",
                    "    'd': S.S_ISDIR(s.st_mode), 'l': S.S_ISLNK(s.st_mode)}))",
                ]
            )
            result = await _run_os_env_async(
                self._os_env.shell,
                f"python3 -c {_shell_quote(_script)}",
            )
            if "error" in result or result.get("exit_code", 1) != 0:
                raise FilesystemPathNotFound(f"Path {path!r} not found")
            try:
                info = _json.loads(result.get("stdout", "{}"))
            except _json.JSONDecodeError as exc:
                raise FilesystemPathNotFound(f"Path {path!r} not found") from exc
        name = os.path.basename(reported) if reported else ""
        entry_type: Literal["file", "directory", "symlink"] = "file"
        if info.get("d"):
            entry_type = "directory"
        elif info.get("l"):
            entry_type = "symlink"
        return FilesystemEntry(
            id=reported or ".",
            name=name or ".",
            path=reported,
            type=entry_type,
            bytes=info["s"] if entry_type == "file" else None,
            modified_at=info["m"],
        )

    async def edit_text(
        self,
        path: str,
        edit: TextEditRequest,
    ) -> EditFileResult:
        """Edit a file via the sandboxed helper.

        Uses ``os_env.edit()`` so the sandbox enforces write access.
        Supports single-pair and batch modes.

        :param path: Relative file path.
        :param edit: The edit request.
        :returns: Edit result with change tracking.
        :raises FilesystemPathNotFound: If the file does not exist.
        :raises InvalidPath: If neither single nor batch mode params
            are provided.
        """
        from omnigent.entities.environment_filesystem import (
            TextReplacement,
        )

        target, direct = self._write_route(path)

        replacements: list[TextReplacement] = []
        if edit.edits is not None:
            replacements = edit.edits
        elif edit.old_text is not None and edit.new_text is not None:
            replacements = [
                TextReplacement(
                    old_text=edit.old_text,
                    new_text=edit.new_text,
                ),
            ]
        else:
            raise InvalidPath("old_text/new_text or edits list is required")

        edits_list = [{"oldText": r.old_text, "newText": r.new_text} for r in replacements]
        single = len(replacements) == 1
        if direct is not None:
            result = await _run_impl_direct(
                _edit_impl,
                direct,
                replacements[0].old_text if single else None,
                replacements[0].new_text if single else None,
                None if single else edits_list,
            )
        elif single:
            result = await _run_os_env_async(
                self._os_env.edit,
                target,
                old_text=replacements[0].old_text,
                new_text=replacements[0].new_text,
            )
        else:
            result = await _run_os_env_async(
                self._os_env.edit,
                target,
                edits=edits_list,
            )

        if "error" in result:
            raise FilesystemPathNotFound(result.get("error", f"Edit failed for {path!r}"))

        total_count = result.get("replacements", len(replacements))
        bytes_written = result.get("bytes_written", 0)

        full = self._resolve(path, need_write=True)
        entry = _entry_from_stat(self._root, full, self._entry_path(full))
        return EditFileResult(
            operation="edit",
            path=path,
            replacements=total_count,
            bytes_before=None,
            bytes_after=bytes_written if bytes_written else None,
            entry=entry,
        )

    async def _stat_via_shell(self, validated: str) -> tuple[int, bool, bool]:
        """Lstat a path via the sandboxed helper.

        :param validated: Validated relative path.
        :returns: Tuple of (size_bytes, is_directory, is_symlink).
        :raises FilesystemPathNotFound: If the path does not exist.
        """
        import json as _json

        # Embed the path as a Python literal via json.dumps and shell-quote
        # the entire script so the caller-controlled path is never interpreted
        # by the shell; see stat() for the full rationale.
        _script = "\n".join(
            [
                "import os, json, stat as S",
                f"p = {_json.dumps(validated)}",
                "s = os.lstat(p)",
                "print(json.dumps({'s': s.st_size, 'd': S.S_ISDIR(s.st_mode),",
                "    'l': S.S_ISLNK(s.st_mode)}))",
            ]
        )
        result = await _run_os_env_async(
            self._os_env.shell,
            f"python3 -c {_shell_quote(_script)}",
        )
        if "error" in result or result.get("exit_code", 1) != 0:
            raise FilesystemPathNotFound(f"Path {validated!r} not found")
        try:
            info = _json.loads(result.get("stdout", "{}"))
        except _json.JSONDecodeError as exc:
            raise FilesystemPathNotFound(
                f"Path {validated!r} not found",
            ) from exc
        return info.get("s", 0), info.get("d", False), info.get("l", False)

    async def _check_dir_empty(self, validated: str) -> bool:
        """Check if a directory is empty via the sandboxed helper.

        :param validated: Validated relative path.
        :returns: ``True`` if the directory has children.
        """
        import json as _json

        # Embed the path as a Python literal via json.dumps and shell-quote
        # the entire script so the caller-controlled path is never interpreted
        # by the shell; see stat() for the full rationale.
        _script = "\n".join(
            [
                "import os",
                f"p = {_json.dumps(validated)}",
                "print(len(os.listdir(p)))",
            ]
        )
        check = await _run_os_env_async(
            self._os_env.shell,
            f"python3 -c {_shell_quote(_script)}",
        )
        count = int(check.get("stdout", "0").strip() or "0")
        return count > 0

    async def delete(
        self,
        path: str,
        *,
        recursive: bool = False,
    ) -> DeleteFilesystemResult:
        """Delete a file or directory via the sandboxed helper.

        :param path: Relative path. Root deletion is rejected.
        :param recursive: Allow recursive directory deletion.
        :returns: Delete result.
        :raises InvalidPath: If attempting to delete the root.
        :raises FilesystemPathNotFound: If the path does not exist.
        :raises DirectoryNotEmpty: If non-empty without recursive.
        """
        target = self._delete_target(path)
        validated = str(target)

        if os.name == "nt":
            try:
                info = await run_sync_on_thread(
                    _stat_path_impl,
                    target,
                    follow_symlinks=False,
                )
                size = int(info["s"])
                is_dir = bool(info["d"])
                is_link = bool(info["l"])
                if is_dir and not recursive:
                    has_children = await run_sync_on_thread(lambda: any(target.iterdir()))
                    if has_children:
                        raise DirectoryNotEmpty(
                            f"Directory {path!r} is not empty; use recursive=true to delete"
                        )
                await run_sync_on_thread(
                    _delete_path_impl,
                    target,
                    is_dir=is_dir,
                    recursive=recursive,
                )
            except DirectoryNotEmpty:
                raise
            except OSError as exc:
                raise FilesystemPathNotFound(str(exc)) from exc
            return DeleteFilesystemResult(
                path=path,
                deleted=True,
                type=_delete_entry_type(is_dir=is_dir, is_symlink=is_link),
                bytes_deleted=size if not is_dir else None,
            )

        size, is_dir, is_link = await self._stat_via_shell(validated)

        if is_dir and not recursive and await self._check_dir_empty(validated):
            raise DirectoryNotEmpty(
                f"Directory {path!r} is not empty; use recursive=true to delete"
            )

        cmd = f"rm -rf {_shell_quote(validated)}" if is_dir else f"rm -f {_shell_quote(validated)}"
        result = await _run_os_env_async(self._os_env.shell, cmd)
        if "error" in result and result.get("exit_code", 0) != 0:
            raise FilesystemPathNotFound(
                result.get("error", f"Delete failed for {path!r}"),
            )

        return DeleteFilesystemResult(
            path=path,
            deleted=True,
            type=_delete_entry_type(is_dir=is_dir, is_symlink=is_link),
            bytes_deleted=size if not is_dir else None,
        )
