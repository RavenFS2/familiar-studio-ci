"""Shared harness-readiness states and harness-family identifiers."""

from __future__ import annotations

from typing import Final, Literal, TypeGuard

HARNESS_BINARY_MISSING: Final[Literal["binary-missing"]] = "binary-missing"
HARNESS_NEEDS_AUTH: Final[Literal["needs-auth"]] = "needs-auth"
HARNESS_VERSION_TOO_LOW: Final[Literal["version-too-low"]] = "version-too-low"
#: The harness cannot run on this machine at all — not a missing binary or a
#: missing login, but a platform that does not provide what it needs (today:
#: the tmux-backed native terminal harnesses on Windows). Unlike the other
#: reasons there is no local fix, so setup flows must not offer one.
HARNESS_UNSUPPORTED_PLATFORM: Final[Literal["unsupported-platform"]] = "unsupported-platform"

HarnessUnavailableReason = Literal[
    "binary-missing", "needs-auth", "version-too-low", "unsupported-platform"
]
HarnessAvailability = Literal[
    True,
    False,
    "binary-missing",
    "needs-auth",
    "version-too-low",
    "unsupported-platform",
]

# Readiness and model-family checks must agree on every Codex spelling.
CODEX_CANONICAL_HARNESSES: Final[frozenset[str]] = frozenset(
    {"codex", "codex-native", "native-codex"}
)


def is_harness_availability(value: object) -> TypeGuard[HarnessAvailability]:
    """Return whether a decoded value is a supported readiness state."""
    return isinstance(value, bool) or value in (
        HARNESS_BINARY_MISSING,
        HARNESS_NEEDS_AUTH,
        HARNESS_VERSION_TOO_LOW,
        HARNESS_UNSUPPORTED_PLATFORM,
    )
