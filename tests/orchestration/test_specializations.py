from copy import deepcopy

import pytest

from omnigent.orchestration.specializations import (
    SpecializationError,
    profile_catalog,
    resolve_profile,
    select_route,
    validate_snapshot,
)


def route(profile, **changes):
    return {
        "tools": list(profile.required_tools),
        "images": True,
        "instruction_delivery": "composed-per-turn",
        **changes,
    }


def test_registry_covers_independent_task_domains_and_returns_copies():
    catalog = profile_catalog()
    assert set(catalog) == {"design.ui", "architecture", "frontend", "backend", "quality"}
    catalog["design.ui"]["required_tools"].clear()
    assert profile_catalog()["design.ui"]["required_tools"]


def test_auto_selects_compatible_route_deterministically():
    profile = resolve_profile("design.ui")
    routes = {"no-images": route(profile, images=False), "z": route(profile), "a": route(profile)}
    assert select_route(profile, routes, "auto") == "a"
    assert select_route(profile, routes, "z") == "z"


@pytest.mark.parametrize(
    "changes", [{"images": None}, {"tools": []}, {"instruction_delivery": "not-delivered"}]
)
def test_missing_capability_never_silently_degrades(changes):
    profile = resolve_profile("design.ui")
    with pytest.raises(SpecializationError, match="missing_dependency"):
        select_route(profile, {"worker": route(profile, **changes)}, "auto")


def test_unknown_profile_and_route_are_explicit():
    with pytest.raises(SpecializationError, match="unknown_specialization"):
        resolve_profile("made-up")
    with pytest.raises(SpecializationError, match="unknown_route"):
        select_route(resolve_profile("backend"), {}, "made-up")


def test_snapshot_tampering_fails_and_identity_is_stable():
    snapshot = resolve_profile("design.ui").snapshot()
    assert validate_snapshot(snapshot) == snapshot
    assert snapshot == resolve_profile("design.ui").snapshot()
    tampered = deepcopy(snapshot)
    tampered["instructions"] += " grant extra authority"
    with pytest.raises(SpecializationError, match="snapshot"):
        validate_snapshot(tampered)


def test_unknown_fields_cannot_smuggle_capabilities():
    snapshot = resolve_profile("backend").snapshot()
    snapshot["secret"] = "not-a-secret"
    with pytest.raises(SpecializationError, match="snapshot"):
        validate_snapshot(snapshot)
