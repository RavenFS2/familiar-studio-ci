"""Task capabilities per harness (dogfood 2026-09-03 P2-1/P2-2)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import omnigent.model_catalog as model_catalog
from omnigent.harness_task_capabilities import (
    capable_subagents,
    missing_task_capabilities,
    normalize_required_capabilities,
    task_capabilities_for_harness,
    task_capability_family,
)


@pytest.mark.parametrize(
    ("harness", "family"),
    [
        ("claude-sdk", "claude"),
        ("claude-native", "claude"),
        ("codex-native", "codex"),
        ("codex", "codex"),
        ("grok", "grok"),
        ("pi", "pi"),
        ("antigravity-native", "antigravity"),
        ("kiro-native", "kiro"),
        ("made-up-harness", None),
        (None, None),
        ("", None),
    ],
)
def test_family_mapping_covers_the_fork_seats(harness: str | None, family: str | None) -> None:
    assert task_capability_family(harness) == family


def test_grok_has_no_vision_but_claude_and_codex_do() -> None:
    """The dogfood failure: a visual task went to a Grok seat that reads PNG bytes as text."""
    assert "vision" not in task_capabilities_for_harness("grok")
    assert {"shell", "filesystem"} <= task_capabilities_for_harness("grok")
    assert "vision" in task_capabilities_for_harness("claude-sdk")
    assert "vision" in task_capabilities_for_harness("codex-native")
    assert missing_task_capabilities("grok", ("vision", "shell")) == ("vision",)
    assert missing_task_capabilities("claude-sdk", ("vision", "shell")) == ()


def test_unknown_harness_claims_nothing() -> None:
    assert task_capabilities_for_harness("made-up-harness") == frozenset()
    assert missing_task_capabilities(None, ("shell",)) == ("shell",)


def test_declared_registry_record_refines_the_static_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harness_plugins as plugins

    record = SimpleNamespace(images=True, shell_tool_name=None)
    monkeypatch.setattr(plugins, "harness_capabilities", lambda: {"grok-native": record})
    assert "vision" in task_capabilities_for_harness("grok")
    record_no_images = SimpleNamespace(images=False, shell_tool_name="bash")
    monkeypatch.setattr(
        plugins, "harness_capabilities", lambda: {"claude-native": record_no_images}
    )
    caps = task_capabilities_for_harness("claude-native")
    assert "vision" not in caps and "shell" in caps


def test_normalize_required_capabilities_validates_the_vocabulary() -> None:
    assert normalize_required_capabilities(None) == ()
    assert normalize_required_capabilities(["Vision", "shell", "vision"]) == ("vision", "shell")
    with pytest.raises(ValueError, match="unknown capability"):
        normalize_required_capabilities(["teleport"])
    with pytest.raises(ValueError, match="must be a list"):
        normalize_required_capabilities("vision")


def test_capable_subagents_names_the_seats_that_can_do_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_catalog, "spec_harness", lambda spec: spec.executor.harness)
    spec = SimpleNamespace(
        sub_agents=[
            SimpleNamespace(name="grok-worker", executor=SimpleNamespace(harness="grok")),
            SimpleNamespace(name="claude-worker", executor=SimpleNamespace(harness="claude-sdk")),
            SimpleNamespace(name="codex-worker", executor=SimpleNamespace(harness="codex-native")),
        ]
    )
    assert capable_subagents(spec, ("vision",)) == ["claude-worker", "codex-worker"]
    assert capable_subagents(spec, ("shell",)) == ["grok-worker", "claude-worker", "codex-worker"]
    assert capable_subagents(SimpleNamespace(sub_agents=None), ("vision",)) == []
