"""Versioned domain workflows independent of provider and execution transport."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any


class SpecializationError(ValueError):
    """A specialization cannot be resolved without weakening its contract."""


@dataclass(frozen=True)
class SpecializationProfile:
    id: str
    description: str
    required_tools: tuple[str, ...]
    images: bool
    instructions: str
    artifacts: tuple[str, ...]
    checks: tuple[str, ...]
    version: int = 1
    read_only: bool = False

    def snapshot(self) -> dict[str, Any]:
        """Return detached JSON data with an exact content identity."""
        body = json.loads(json.dumps(asdict(self)))
        body["digest"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return body


_READ = ("sys_os_read",)
_WRITE = (*_READ, "sys_os_write")
_BROWSER = ("browser_navigate", "browser_snapshot", "browser_screenshot")
_PROFILES = (
    SpecializationProfile(
        "design.ui",
        "Create and visually validate interface designs and interactive prototypes.",
        (*_WRITE, *_BROWSER, "sys_os_view_image"),
        True,
        "Inspect existing product and design constraints. Record reasonable assumptions. "
        "Design the main, empty, loading and error states appropriate to the task. "
        "Create an openable prototype in the assigned workspace. Render it with browser_navigate, "
        "inspect browser_snapshot and browser_screenshot, and inspect the resulting image. "
        "Correct layout and interaction defects before delivery. If rendering is unavailable, "
        "report the dependency failure; never claim visual verification from source alone.",
        ("prototype", "design-decisions", "screenshots"),
        ("prototype-opens", "required-states", "visual-review"),
    ),
    SpecializationProfile(
        "architecture",
        "Analyze system boundaries, alternatives, contracts and migration risks.",
        _WRITE,
        False,
        "Read the actual consumers and dependencies. Compare alternatives against the goal. "
        "Specify interfaces, authority boundaries, failure/recovery behavior and migration order. "
        "Resolve ordinary choices autonomously and explain assumptions. Verify every referenced "
        "integration point in source. Hand off concrete contracts and acceptance criteria.",
        ("architecture-decisions", "interface-contracts", "migration-plan"),
        ("consumer-trace", "contract-consistency", "failure-path-review"),
    ),
    SpecializationProfile(
        "frontend",
        "Implement and validate user-facing behavior from accepted design artifacts.",
        (*_WRITE, *_BROWSER),
        True,
        "Read accepted design artifacts and their digests. Implement the requested behavior "
        "and necessary responsive, empty and error states. Exercise interactions in the browser, "
        "inspect screenshots and console failures, and correct defects. Run available focused "
        "checks through the authorized verification path. Report missing dependencies explicitly.",
        ("implementation", "screenshots", "interaction-evidence"),
        ("interaction-check", "responsive-check", "focused-tests"),
    ),
    SpecializationProfile(
        "backend",
        "Implement service contracts, persistence and explicit failure handling.",
        _WRITE,
        False,
        "Inspect callers, contracts and existing tests. Implement the bounded service change. "
        "Cover success, invalid input, missing dependency and relevant persistence/recovery. "
        "Run focused checks through the authorized verification path; do not change production "
        "data or execute a migration outside the task's authority. Hand off exact artifacts.",
        ("implementation", "contract-tests", "verification-evidence"),
        ("success-path", "failure-path", "focused-tests"),
    ),
    SpecializationProfile(
        "quality",
        "Independently inspect exact artifacts and return reproducible findings.",
        _READ,
        False,
        "Review the supplied exact artifact digests against acceptance. Reproduce suspected "
        "defects using authorized checks and distinguish observation from inference. Return "
        "findings with reproduction and expected behavior to the owning specialist; do not "
        "repair their artifacts. Recheck corrected digests before recommending acceptance.",
        ("review-findings", "verification-evidence"),
        ("exact-artifact-review", "acceptance-coverage"),
        read_only=True,
    ),
)


def resolve_profile(task_kind: str) -> SpecializationProfile:
    for profile in _PROFILES:
        if profile.id == task_kind:
            return profile
    raise SpecializationError("unknown_specialization: use a task_kind from the catalog")


def profile_catalog() -> dict[str, dict[str, Any]]:
    return {profile.id: profile.snapshot() for profile in _PROFILES}


def validate_snapshot(snapshot: Any) -> dict[str, Any]:
    """Only accept an exact trusted version, never caller-supplied instructions.

    Retain prior versions in this registry when introducing new profile versions.
    Unknown versions fail closed rather than silently changing an active task.
    """
    if isinstance(snapshot, dict):
        for profile in _PROFILES:
            expected = profile.snapshot()
            if snapshot == expected:
                return expected
    raise SpecializationError("invalid_specialization_snapshot: unknown or modified version")


def select_route(
    profile: SpecializationProfile,
    capabilities: dict[str, dict[str, Any]],
    requested: str,
    *,
    cooldown_map: Mapping[tuple[str, str], Any] | None = None,
) -> str:
    """Pick a declared route that satisfies *profile*.

    ``cooldown_map`` names provider lanes — ``(provider_family, account_key)``
    — currently rate-limited or quota-exhausted. It filters *automatic*
    selection only: an explicitly pinned route remains the caller's decision,
    since refusing it would turn a transient limit into an unroutable project.
    A route that declares no provenance cannot be matched to a lane, so a
    cooldown never excludes it.
    """
    if requested != "auto" and requested not in capabilities:
        raise SpecializationError("unknown_route: route is not declared by the project root")
    cooled = cooldown_map if requested == "auto" and cooldown_map else {}
    candidates = sorted(capabilities) if requested == "auto" else [requested]
    for name in candidates:
        facts = capabilities[name]
        lane = (facts.get("provider_family"), facts.get("account_key"))
        if all(isinstance(part, str) for part in lane) and lane in cooled:
            continue
        if facts.get("model_compatible") is False:
            continue
        if facts.get("instruction_delivery") in {None, "unknown", "not-delivered"}:
            continue
        if profile.images and facts.get("images") is not True:
            continue
        if set(profile.required_tools).issubset(facts.get("tools", ())):
            return name
    raise SpecializationError("missing_dependency: no compatible declared route for " + profile.id)
