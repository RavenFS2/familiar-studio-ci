"""Tests for failure-message normalization and fingerprint identity."""

from __future__ import annotations

import pytest

from omnigent.failure_ledger.normalization import (
    MAX_NORMALIZED_CHARS,
    failure_fingerprint,
    normalization_rules,
    normalize_message,
)

# Real messages taken from this platform's own conversation stores.
QUOTA_610 = "inner executor error: You've hit your session limit \u00b7 resets 6:10pm (UTC)"
QUOTA_1150 = "inner executor error: You've hit your session limit \u00b7 resets 11:50pm (UTC)"
CODEX_TURN_ID = (
    "inner executor error: Codex native executor error: {'code': -32600, "
    "'message': 'expected active turn id `3f2b1a4c-1111-2222-3333-444455556666` "
    "but found `aa11bb22-cccc-dddd-eeee-ffff00001111`'}"
)
CODEX_GOAL = (
    "inner executor error: Codex native executor error: {'code': -32600, "
    "'message': 'goal objective must be at most 4000 characters'}"
)
MODEL_A = (
    "inner executor error: There's an issue with the selected model (gpt-5.6-sol). "
    "It may not exist or you may not have access to it."
)
MODEL_B = (
    "inner executor error: There's an issue with the selected model (codex). "
    "It may not exist or you may not have access to it."
)


def _fp(message: str, *, source: str = "execution", code: str = "RuntimeError") -> str:
    return failure_fingerprint(
        source=source, code=code, normalized_message=normalize_message(message)
    )


# ── The reason this module exists ────────────────────────────────


def test_quota_wall_with_different_reset_clocks_is_one_failure_class() -> None:
    # 25 of 59 real failures differed only in the reset clock. Raw-text
    # dedupe would report 8 unrelated one-offs instead of one wall.
    assert normalize_message(QUOTA_610) == normalize_message(QUOTA_1150)
    assert _fp(QUOTA_610) == _fp(QUOTA_1150)
    assert "<time>" in normalize_message(QUOTA_610)


def test_selected_model_ids_fold_into_one_class() -> None:
    assert normalize_message(MODEL_A) == normalize_message(MODEL_B)
    assert "(<model>)" in normalize_message(MODEL_A)


# ── The reason it is narrow ──────────────────────────────────────


def test_jsonrpc_error_code_survives_normalization() -> None:
    # -32600 is a signal, not noise: blanket integer scrubbing would
    # merge distinct protocol faults into one entry.
    assert "-32600" in normalize_message(CODEX_TURN_ID)


def test_distinct_protocol_faults_stay_distinct() -> None:
    assert _fp(CODEX_TURN_ID) != _fp(CODEX_GOAL)


def test_watchdog_durations_survive() -> None:
    idle = "turn exceeded the 600s harness idle watchdog (no events for 600s)"
    absolute = "turn exceeded the 3600s harness absolute watchdog (total duration cap)"
    assert "600s" in normalize_message(idle)
    assert "3600s" in normalize_message(absolute)
    assert _fp(idle) != _fp(absolute)


# ── Rule coverage ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "placeholder"),
    [
        ("failed at 2026-08-31T11:04:05Z during dispatch", "<timestamp>"),
        ("resets 6:10pm (UTC)", "<time>"),
        ("candidate a251be951f01c8cb624e4922f3d499076a3e8ba6 rejected", "<digest>"),
        ("session 3f2b1a4c-1111-2222-3333-444455556666 died", "<uuid>"),
        ("turn resp_fbedee9942eb41bf90cf26d3 failed", "<id>"),
        ("cannot read D:\\FS-worktrees\\failure-ledger\\x.py", "<path>"),
        ("cannot read /home/user/fs-server/omnigent/x.py", "<path>"),
    ],
)
def test_volatile_spans_are_replaced(raw: str, placeholder: str) -> None:
    assert placeholder in normalize_message(raw)


def test_whitespace_is_collapsed() -> None:
    assert normalize_message("a\n\n  b\tc  ") == "a b c"


def test_long_message_is_capped() -> None:
    assert len(normalize_message("x" * (MAX_NORMALIZED_CHARS * 3))) == MAX_NORMALIZED_CHARS


def test_empty_message_normalizes_to_empty() -> None:
    assert normalize_message("") == ""


def test_non_string_message_is_a_programming_error() -> None:
    with pytest.raises(TypeError):
        normalize_message(None)  # type: ignore[arg-type]


# ── Fingerprint properties ───────────────────────────────────────


def test_fingerprint_is_deterministic_and_hex() -> None:
    first = _fp(QUOTA_610)
    assert first == _fp(QUOTA_610)
    assert len(first) == 64
    assert set(first) <= set("0123456789abcdef")


def test_fingerprint_separates_source_and_code() -> None:
    same_text = "boom"
    assert _fp(same_text, source="execution") != _fp(same_text, source="gate")
    assert _fp(same_text, code="RuntimeError") != _fp(same_text, code="TimeoutError")


def test_fingerprint_components_are_delimited() -> None:
    # Without a delimiter, ("ab", "c") and ("a", "bc") would collide.
    left = failure_fingerprint(source="ab", code="c", normalized_message="d")
    right = failure_fingerprint(source="a", code="bc", normalized_message="d")
    assert left != right


def test_fingerprint_rejects_non_strings() -> None:
    with pytest.raises(TypeError):
        failure_fingerprint(source="execution", code=None, normalized_message="x")  # type: ignore[arg-type]


# ── Reviewability ────────────────────────────────────────────────


def test_every_rule_states_what_grounds_it() -> None:
    domain, rules = normalization_rules()
    assert domain[0] == "domain"
    assert domain[1].endswith(".v1")
    assert rules, "the rule inventory must not be empty"
    for name, grounded in rules:
        assert name
        assert len(grounded) > 20, f"rule {name} has no real grounding text"
