"""Tests for the active-wave admission kernel (FS-WAVE-01)."""

from __future__ import annotations

import pytest

from omnigent.orchestration import wave_admission
from omnigent.orchestration.team_blueprint import (
    _is_canonical_scope as blueprint_is_canonical_scope,
)
from omnigent.orchestration.team_blueprint import (
    _scopes_overlap as blueprint_scopes_overlap,
)
from omnigent.orchestration.wave_admission import (
    ADMITTED,
    FAMILY_SEAT_LIMIT_REACHED,
    MALFORMED_ADMISSION_INPUT,
    REFUSED,
    SCOPE_HELD_BY_RUNNING_SEAT,
    SEAT_ALREADY_RUNNING,
    SEAT_SCOPE_NOT_CANONICAL,
    WAVE_SEAT_LIMIT_REACHED,
    AdmissionRequest,
    RunningSeat,
    WaveLimits,
    admit_seat,
    admit_wave,
)


def _running(seat_id: str = "w-1", scopes: tuple[str, ...] = ("src/core",), **overrides):
    fields: dict[str, object] = {
        "seat_id": seat_id,
        "agent_name": "codex",
        "provider_family": "openai",
        "scopes": scopes,
    }
    fields.update(overrides)
    return RunningSeat(**fields)  # type: ignore[arg-type]


def _request(seat_id: str = "w-2", scopes: tuple[str, ...] = ("src/api",), **overrides):
    fields: dict[str, object] = {
        "seat_id": seat_id,
        "agent_name": "claude_code",
        "provider_family": "anthropic",
        "scopes": scopes,
    }
    fields.update(overrides)
    return AdmissionRequest(**fields)  # type: ignore[arg-type]


# ── Admission basics ─────────────────────────────────────────────


def test_empty_machine_admits():
    decision = admit_seat(_request(), [])
    assert decision.outcome == ADMITTED
    assert decision.reason_codes == ()
    assert decision.blocking_seats == ()


def test_read_only_seat_admits_alongside_writers():
    decision = admit_seat(_request(scopes=()), [_running(scopes=("src",))])
    assert decision.outcome == ADMITTED


def test_read_only_running_seat_never_blocks():
    reviewer = _running(seat_id="rev-1", scopes=())
    decision = admit_seat(_request(scopes=("src/core",)), [reviewer])
    assert decision.outcome == ADMITTED


def test_duplicate_seat_id_refused_and_named():
    decision = admit_seat(_request(seat_id="w-1"), [_running(seat_id="w-1")])
    assert decision.outcome == REFUSED
    assert decision.reason_codes == (SEAT_ALREADY_RUNNING,)
    assert decision.blocking_seats == ("w-1",)


# ── Scope exclusivity ────────────────────────────────────────────


def test_equal_scope_refused():
    decision = admit_seat(_request(scopes=("src/core",)), [_running(scopes=("src/core",))])
    assert decision.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)
    assert decision.blocking_seats == ("w-1",)


def test_request_scope_nested_under_running_scope_refused():
    decision = admit_seat(_request(scopes=("src/core/utils",)), [_running(scopes=("src/core",))])
    assert decision.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)


def test_running_scope_nested_under_request_scope_refused():
    decision = admit_seat(_request(scopes=("src",)), [_running(scopes=("src/core",))])
    assert decision.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)


def test_sibling_scopes_admit():
    decision = admit_seat(_request(scopes=("src/api",)), [_running(scopes=("src/core",))])
    assert decision.outcome == ADMITTED


def test_scope_comparison_is_case_sensitive():
    decision = admit_seat(_request(scopes=("SRC/core",)), [_running(scopes=("src/core",))])
    assert decision.outcome == ADMITTED


@pytest.mark.parametrize(
    "scope",
    ["src\\core", "/abs", "src/../etc", "src//core", "src/core/", " trailing", ""],
)
def test_non_canonical_request_scope_refused(scope: str):
    decision = admit_seat(_request(scopes=(scope,)), [])
    assert decision.reason_codes == (SEAT_SCOPE_NOT_CANONICAL,)
    assert decision.outcome == REFUSED


def test_multiple_scope_violations_name_every_blocking_seat():
    running = [
        _running(seat_id="w-1", scopes=("src/core",)),
        _running(seat_id="w-3", scopes=("src/api/handlers",)),
    ]
    decision = admit_seat(_request(seat_id="w-2", scopes=("src/api", "src/core/auth")), running)
    assert decision.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)
    assert decision.blocking_seats == ("w-1", "w-3")


# ── Concurrency ceilings ─────────────────────────────────────────


def test_wave_limit_boundary():
    one = [_running("w-1"), _running("w-2", scopes=("src/extra",))]
    assert admit_seat(_request(), one[:1], WaveLimits(max_concurrent_seats=2)).outcome == ADMITTED
    decision = admit_seat(_request(seat_id="w-9"), one, WaveLimits(max_concurrent_seats=2))
    assert decision.reason_codes == (WAVE_SEAT_LIMIT_REACHED,)


def test_family_limit_refused_and_names_same_family_seats():
    running = [
        _running("w-1", scopes=("src/core",)),
        _running("w-3", scopes=("src/api",), provider_family="anthropic"),
    ]
    decision = admit_seat(
        _request(scopes=("src/extra",)), running, WaveLimits(max_seats_per_family=1)
    )
    assert decision.reason_codes == (FAMILY_SEAT_LIMIT_REACHED,)
    assert decision.blocking_seats == ("w-3",)


def test_no_declared_limit_means_no_cap():
    running = [_running(f"w-{n}", scopes=(f"src/{n}",)) for n in range(1, 6)]
    decision = admit_seat(_request(seat_id="w-9"), running, WaveLimits())
    assert decision.outcome == ADMITTED


def test_all_codes_returned_in_canonical_priority_order():
    running = [
        _running("w-1", scopes=("src/api",)),
        _running("w-3", scopes=("src/extra",), provider_family="anthropic"),
    ]
    limits = WaveLimits(max_concurrent_seats=1, max_seats_per_family=1)
    decision = admit_seat(_request(), running, limits)
    assert decision.reason_codes == (
        SCOPE_HELD_BY_RUNNING_SEAT,
        WAVE_SEAT_LIMIT_REACHED,
        FAMILY_SEAT_LIMIT_REACHED,
    )


# ── Fail-closed totality ─────────────────────────────────────────


@pytest.mark.parametrize(
    "request_obj",
    [
        None,
        "garbage",
        _request(seat_id=""),
        _request(agent_name=""),
        _request(provider_family=""),
    ],
)
def test_malformed_request_fails_closed(request_obj):
    decision = admit_seat(request_obj, [_running()])
    assert decision.outcome == REFUSED
    assert decision.reason_codes == (MALFORMED_ADMISSION_INPUT,)


def test_malformed_running_and_limits_fail_closed():
    assert admit_seat(_request(), ["garbage"]).reason_codes == (MALFORMED_ADMISSION_INPUT,)
    assert admit_seat(_request(), [_running(seat_id="")]).reason_codes == (
        MALFORMED_ADMISSION_INPUT,
    )
    assert admit_seat(_request(), [], WaveLimits(max_concurrent_seats=0)).reason_codes == (
        MALFORMED_ADMISSION_INPUT,
    )
    assert admit_seat(_request(), [], WaveLimits(max_seats_per_family=True)).reason_codes == (
        MALFORMED_ADMISSION_INPUT,
    )
    broken = _request()
    object.__setattr__(broken, "scopes", ["src/api"])  # list, not tuple
    assert admit_seat(broken, []).reason_codes == (MALFORMED_ADMISSION_INPUT,)


def test_kernel_never_raises_on_garbage():
    decision = admit_seat("garbage", "garbage", "garbage")  # type: ignore[arg-type]
    assert decision.outcome == REFUSED
    assert decision.reason_codes == (MALFORMED_ADMISSION_INPUT,)


# ── Wave folding ─────────────────────────────────────────────────


def test_admit_wave_blocks_second_seat_on_first_admission():
    requests = [
        _request(seat_id="w-1", scopes=("src/core",)),
        _request(seat_id="w-2", scopes=("src/core",)),
    ]
    first, second = admit_wave(requests, [], WaveLimits(max_concurrent_seats=4))
    assert first.outcome == ADMITTED
    assert second.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)
    assert second.blocking_seats == ("w-1",)


def test_admit_wave_enforces_limits_sequentially():
    requests = [_request(seat_id=f"w-{n}", scopes=(f"src/{n}",)) for n in range(1, 4)]
    decisions = admit_wave(requests, [], WaveLimits(max_concurrent_seats=2))
    assert [d.outcome for d in decisions] == [ADMITTED, ADMITTED, REFUSED]
    assert decisions[2].reason_codes == (WAVE_SEAT_LIMIT_REACHED,)


def test_admit_wave_does_not_mutate_the_running_set():
    running = [_running("w-1", scopes=("src/core",))]
    admit_wave([_request(seat_id="w-2", scopes=("src/api",))], running)
    assert len(running) == 1


# ── Drift guard: scope semantics stay identical to the blueprint ──


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("src/core", True),
        ("src/core/utils", True),
        ("src\\core", False),
        ("/abs", False),
        ("src/../etc", False),
        ("src//core", False),
        ("src/core/", False),
        (" trailing", False),
        ("", False),
        (".", False),
        ("..", False),
    ],
)
def test_canonical_scope_matches_team_blueprint(scope: str, expected: bool):
    assert wave_admission._is_canonical_scope(scope) is expected
    assert blueprint_is_canonical_scope(scope) is expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("src", "src/core", True),
        ("src/core", "src", True),
        ("src/core", "src/core", True),
        ("src/core", "src/api", False),
        ("src/core", "docs", False),
        ("src/core-x", "src/core", False),
    ],
)
def test_scopes_overlap_matches_team_blueprint(left: str, right: str, expected: bool):
    assert wave_admission._scopes_overlap(left, right) is expected
    assert blueprint_scopes_overlap(left, right) is expected


# ── Regression: scope coercion must not launder malformed input ──


def test_bare_string_scopes_fail_closed_on_running_seat():
    # A bare str used to explode into single-character scopes via tuple()
    # coercion, silently defeating scope exclusivity (review finding).
    laundered = _running(seat_id="w-1", scopes="src/api")  # type: ignore[arg-type]
    decision = admit_seat(_request(scopes=("src/api",)), [laundered])
    assert decision.outcome == REFUSED
    assert decision.reason_codes == (MALFORMED_ADMISSION_INPUT,)


def test_bare_string_scopes_fail_closed_on_request():
    decision = admit_seat(_request(scopes="backend"), [])  # type: ignore[arg-type]
    assert decision.outcome == REFUSED
    assert decision.reason_codes == (MALFORMED_ADMISSION_INPUT,)


def test_list_scopes_are_normalized_to_tuple():
    request = AdmissionRequest(
        seat_id="w-2",
        agent_name="claude_code",
        provider_family="anthropic",
        scopes=["src/api"],
    )
    assert request.scopes == ("src/api",)
    assert admit_seat(request, []).outcome == ADMITTED
