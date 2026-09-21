"""Three SHAs, and never a match the platform cannot actually prove."""

from omnigent.orchestration.build_identity import (
    IDENTICAL,
    LIVE_UNKNOWN,
    MALFORMED_SHA,
    PACKAGED_UNKNOWN,
    REBUILD_REQUIRED,
    RESTART_REQUIRED,
    SOURCE_UNKNOWN,
    build_identity,
)

A = "a" * 40
B = "b" * 40


def test_all_three_equal_is_the_only_match():
    identity = build_identity(A, A, A)
    assert identity.matches is True
    assert identity.rebuild_required is False
    assert identity.reason_codes == (IDENTICAL,)
    assert (identity.source, identity.packaged, identity.live) == (A, A, A)


def test_source_ahead_of_the_package_asks_for_a_rebuild():
    identity = build_identity(A, B, B)
    assert identity.matches is False
    assert identity.rebuild_required is True
    assert identity.reason_codes == (REBUILD_REQUIRED,)


def test_a_package_the_process_never_loaded_asks_for_a_restart():
    identity = build_identity(A, A, B)
    assert identity.matches is False
    assert identity.rebuild_required is False
    assert identity.reason_codes == (RESTART_REQUIRED,)


def test_both_gaps_are_reported_in_a_stable_order():
    identity = build_identity(A, B, "c" * 40)
    assert identity.reason_codes == (REBUILD_REQUIRED, RESTART_REQUIRED)
    assert identity.matches is False


def test_an_unknown_input_is_never_a_false_match():
    for source, packaged, live, code in (
        (None, A, A, SOURCE_UNKNOWN),
        (A, None, A, PACKAGED_UNKNOWN),
        (A, A, None, LIVE_UNKNOWN),
    ):
        identity = build_identity(source, packaged, live)
        assert identity.matches is None, code
        assert code in identity.reason_codes
    # Nothing known at all: still an answer, still not a match.
    blank = build_identity(None, None, None)
    assert blank.matches is None and blank.rebuild_required is None
    assert blank.reason_codes == (SOURCE_UNKNOWN, PACKAGED_UNKNOWN, LIVE_UNKNOWN)


def test_rebuild_is_unknown_when_either_side_is_unknown():
    assert build_identity(None, A, A).rebuild_required is None
    assert build_identity(A, None, None).rebuild_required is None
    # A known source/package pair still answers, even with no live stamp.
    ahead = build_identity(A, B, None)
    assert ahead.rebuild_required is True and ahead.matches is None


def test_an_abbreviated_sha_matches_its_full_form():
    identity = build_identity(A[:12], A, A)
    assert identity.matches is True
    assert identity.reason_codes == (IDENTICAL,)
    assert identity.source == A[:12], "the reported value is what was read, never rewritten"


def test_a_value_that_is_not_a_sha_reads_as_unknown_not_as_different():
    identity = build_identity("not-a-sha", A, A)
    assert identity.source is None
    assert identity.matches is None
    assert MALFORMED_SHA in identity.reason_codes
    assert SOURCE_UNKNOWN in identity.reason_codes
    # Too short to be an honest abbreviation.
    assert build_identity("abc", A, A).source is None


def test_case_and_whitespace_do_not_invent_a_difference():
    identity = build_identity(f"  {A.upper()}\n", A, A)
    assert identity.matches is True and identity.reason_codes == (IDENTICAL,)
