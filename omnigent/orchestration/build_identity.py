"""Compare the three SHAs a deployment actually has: source, package, process.

On 2026-09-15 the running desktop lagged its source by hours and nothing in
the server could say so: ``/v1/info`` served one stamp — the commit the
*package* was built from — and the only three-SHA invariant lived in an
external QA script. An operator reading a green ``build_commit`` could not
tell a current deployment from one whose source had moved on, or from one
whose backend on disk had been replaced without a restart.

This kernel is the comparison, and nothing else: no git, no filesystem, no
clock. Its contract is that an unknown input can never produce a match.
``matches`` and ``rebuild_required`` are three-valued — ``None`` means "not
determined", which is different from ``False`` ("determined, and they
differ") and is what an absent stamp must yield.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The source checkout's HEAD was not resolvable.
SOURCE_UNKNOWN = "SOURCE_UNKNOWN"
#: The packaged build stamp is absent (a source checkout never built).
PACKAGED_UNKNOWN = "PACKAGED_UNKNOWN"
#: The running process carries no stamp.
LIVE_UNKNOWN = "LIVE_UNKNOWN"
#: A value was present but is not a commit id; read as unknown, never compared.
MALFORMED_SHA = "MALFORMED_SHA"
#: Source has moved past the package: rebuild before trusting the deployment.
REBUILD_REQUIRED = "REBUILD_REQUIRED"
#: The package on disk is not what this process loaded: restart it.
RESTART_REQUIRED = "RESTART_REQUIRED"
#: Every known SHA agrees.
IDENTICAL = "IDENTICAL"

#: Shortest abbreviation git itself considers usable, and the shortest this
#: kernel will compare: fewer characters collide too easily to call a match.
_MIN_ABBREVIATION = 7

_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")

_REASON_ORDER = (
    MALFORMED_SHA,
    SOURCE_UNKNOWN,
    PACKAGED_UNKNOWN,
    LIVE_UNKNOWN,
    REBUILD_REQUIRED,
    RESTART_REQUIRED,
    IDENTICAL,
)


@dataclass(frozen=True, slots=True)
class BuildIdentity:
    """What the three stamps say about one deployment.

    :param source: The source checkout's HEAD, or ``None``.
    :param packaged: The commit the package on disk was built from, or ``None``.
    :param live: The commit the running process was built from, or ``None``.
    :param matches: ``True`` when all three are known and agree, ``False``
        when all three are known and differ, ``None`` when any is unknown.
    :param rebuild_required: ``True`` when source and package are both known
        and differ, ``False`` when they agree, ``None`` when either is
        unknown.
    :param reason_codes: Ordered codes explaining the verdict.
    """

    source: str | None
    packaged: str | None
    live: str | None
    matches: bool | None
    rebuild_required: bool | None
    reason_codes: tuple[str, ...]


def _normalize(value: str | None) -> tuple[str | None, bool]:
    """Return ``(comparable_sha, malformed)`` for one reported value."""
    if value is None:
        return None, False
    if not isinstance(value, str):
        return None, True
    candidate = value.strip().lower()
    if not candidate:
        return None, False
    return (candidate, False) if _SHA_RE.match(candidate) else (None, True)


def _same(left: str | None, right: str | None) -> bool | None:
    """Compare two commit ids, honouring abbreviations; ``None`` when unknown."""
    if left is None or right is None:
        return None
    width = min(len(left), len(right))
    if width < _MIN_ABBREVIATION:
        return None
    return left[:width] == right[:width]


def build_identity(
    source_sha: str | None, packaged_sha: str | None, live_sha: str | None
) -> BuildIdentity:
    """
    Compare a deployment's source, packaged and live commit ids.

    :param source_sha: HEAD of the source checkout.
    :param packaged_sha: Stamp of the build artifact on disk.
    :param live_sha: Stamp the running process itself carries.
    :returns: The :class:`BuildIdentity`. Reported values are what was read,
        never rewritten; only the comparison normalizes case and width.
    """
    source, source_bad = _normalize(source_sha)
    packaged, packaged_bad = _normalize(packaged_sha)
    live, live_bad = _normalize(live_sha)

    codes: set[str] = set()
    if source_bad or packaged_bad or live_bad:
        codes.add(MALFORMED_SHA)
    for value, code in (
        (source, SOURCE_UNKNOWN),
        (packaged, PACKAGED_UNKNOWN),
        (live, LIVE_UNKNOWN),
    ):
        if value is None:
            codes.add(code)

    built = _same(source, packaged)
    loaded = _same(packaged, live)
    rebuild_required = None if built is None else not built
    if rebuild_required:
        codes.add(REBUILD_REQUIRED)
    if loaded is False:
        codes.add(RESTART_REQUIRED)

    if built is None or loaded is None:
        matches = None
    else:
        matches = built and loaded
    if matches:
        codes.add(IDENTICAL)

    return BuildIdentity(
        source=source_sha.strip() if isinstance(source_sha, str) and source else None,
        packaged=packaged_sha.strip() if isinstance(packaged_sha, str) and packaged else None,
        live=live_sha.strip() if isinstance(live_sha, str) and live else None,
        matches=matches,
        rebuild_required=rebuild_required,
        reason_codes=tuple(code for code in _REASON_ORDER if code in codes),
    )
