"""Read this deployment's three commit ids: source checkout, package, process.

The kernel in :mod:`omnigent.orchestration.build_identity` compares them; this
module is the only part that touches git, the filesystem and the clock.

``packaged`` and ``live`` come from the same stamp
(``omnigent/_build_info.py``, written by ``setup.py``'s ``build_py`` and
verified by ``scripts/desktop_release_build.ps1``) but are deliberately read
by different means: ``live`` is the value this process imported at start,
``packaged`` is what the file on disk says right now. They differ exactly
when the backend on disk was replaced without restarting it — the case an
operator otherwise discovers hours later.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from omnigent.orchestration.build_identity import BuildIdentity, build_identity
from omnigent.update_check import _read_build_info

#: Absolute path of the source checkout this deployment is built from. Unset
#: means "no source to compare against", which reports unknown, never a match.
SOURCE_REPO_ENV = "FAMILIAR_SOURCE_REPO"

#: git must never hold the request loop; a checkout on a stalled mount fails
#: the read instead.
GIT_TIMEOUT_S = 5

#: How long one resolved HEAD is reused. Long enough that polling the endpoint
#: cannot turn into a git loop, short enough to notice a commit promptly.
CACHE_TTL_S = 30

_COMMIT_SHA_RE = re.compile(r"COMMIT_SHA\s*:\s*str\s*=\s*['\"]([0-9a-fA-F]*)['\"]")


def _stamp_path() -> Path:
    """Path of the build stamp next to the installed package."""
    import omnigent

    return Path(omnigent.__file__).resolve().parent / "_build_info.py"


def _run_git(args: list[str], timeout: float) -> Any:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


class BuildProvenance:
    """Resolve the three SHAs, each failing to ``None`` on its own.

    :param repo_path: Source checkout; defaults to :data:`SOURCE_REPO_ENV`.
    :param run: Injectable process runner, so tests need no git.
    :param packaged: Override for the on-disk package stamp reader.
    :param live: Override for the running process's stamp reader.
    :param clock: Injectable monotonic-ish clock for the cache window.
    """

    def __init__(
        self,
        repo_path: str | None = None,
        *,
        run: Callable[[list[str], float], Any] | None = None,
        packaged: Callable[[], str | None] | None = None,
        live: Callable[[], str | None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.repo_path = repo_path if repo_path is not None else os.environ.get(SOURCE_REPO_ENV)
        self._run = run or _run_git
        self._packaged = packaged
        self._live = live
        self._clock = clock or time.monotonic
        self._cached: tuple[float, str | None] | None = None

    def source_sha(self) -> str | None:
        """HEAD of the configured source checkout, or ``None``.

        Every failure — no configured path, no git, a stalled checkout, a
        non-zero exit — is ``None``. An unknown source is reported as unknown;
        it must never be filled in with the package's own stamp.
        """
        if not self.repo_path:
            return None
        now = self._clock()
        if self._cached is not None and now - self._cached[0] < CACHE_TTL_S:
            return self._cached[1]
        resolved: str | None = None
        try:
            result = self._run(["git", "-C", self.repo_path, "rev-parse", "HEAD"], GIT_TIMEOUT_S)
            if getattr(result, "returncode", 1) == 0:
                candidate = (getattr(result, "stdout", "") or "").strip()
                resolved = candidate or None
        except (OSError, subprocess.SubprocessError, TimeoutError, ValueError):
            resolved = None
        self._cached = (now, resolved)
        return resolved

    def packaged_sha(self) -> str | None:
        """The commit the package **on disk** was built from, or ``None``."""
        if self._packaged is not None:
            return self._packaged()
        try:
            text = _stamp_path().read_text(encoding="utf-8")
        except OSError:
            return None
        match = _COMMIT_SHA_RE.search(text)
        if match is None:
            return None
        return match.group(1) or None

    def live_sha(self) -> str | None:
        """The commit **this process** was built from, or ``None``.

        The same value ``/v1/info`` serves, read through the module the
        process imported at start rather than from the file.
        """
        if self._live is not None:
            return self._live()
        info = _read_build_info()
        if info is None:
            return None
        return info[1] or None

    def identity(self) -> BuildIdentity:
        """Resolve all three and compare them with the pure kernel."""
        return build_identity(self.source_sha(), self.packaged_sha(), self.live_sha())
