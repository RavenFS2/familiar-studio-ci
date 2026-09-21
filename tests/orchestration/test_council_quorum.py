"""A council round closes on quorum plus a seat timeout, never on one silent seat."""

import pytest

from omnigent.orchestration.council_quorum import (
    MALFORMED_QUORUM_INPUT,
    QUORUM_NOT_REACHED,
    ROUND_NOT_OPENED,
    SEAT_ABSENT_AT_QUORUM,
    SEAT_TIMEOUT_PENDING,
    evaluate_quorum,
)

SEATS = ("product", "technical", "delivery")


def test_all_seats_submitted_advances_without_codes():
    verdict = evaluate_quorum(SEATS, SEATS, 0.0, 1.0, seat_timeout_s=900)
    assert verdict.advance is True
    assert verdict.absent == ()
    assert verdict.reason_codes == ()
    assert verdict.remaining_s == 0.0


def test_quorum_waits_for_the_seat_timeout():
    verdict = evaluate_quorum(SEATS, ("product", "technical"), 1000.0, 1899.9, seat_timeout_s=900)
    assert verdict.advance is False
    assert verdict.reason_codes == (SEAT_TIMEOUT_PENDING,)
    assert verdict.absent == ("delivery",)
    assert verdict.remaining_s == pytest.approx(0.1)


def test_quorum_after_the_timeout_advances_and_names_the_absent_seat():
    verdict = evaluate_quorum(SEATS, ("technical", "product"), 1000.0, 1900.0, seat_timeout_s=900)
    assert verdict.advance is True
    assert verdict.reason_codes == (SEAT_ABSENT_AT_QUORUM,)
    assert verdict.absent == ("delivery",)
    assert verdict.remaining_s == 0.0


def test_below_quorum_never_advances_however_long_it_waits():
    verdict = evaluate_quorum(SEATS, ("product",), 0.0, 1e9, seat_timeout_s=900)
    assert verdict.advance is False
    assert verdict.reason_codes == (QUORUM_NOT_REACHED,)
    assert verdict.absent == ("technical", "delivery")


def test_a_round_that_never_opened_cannot_time_out():
    verdict = evaluate_quorum(SEATS, ("product", "technical"), None, 1e9, seat_timeout_s=900)
    assert verdict.advance is False
    assert verdict.reason_codes == (ROUND_NOT_OPENED,)


def test_a_raised_quorum_requires_more_seats():
    verdict = evaluate_quorum(
        SEATS, ("product", "technical"), 0.0, 1e9, min_quorum=3, seat_timeout_s=900
    )
    assert verdict.advance is False
    assert verdict.reason_codes == (QUORUM_NOT_REACHED,)


@pytest.mark.parametrize(
    ("seats", "submitted", "opened", "now", "options"),
    [
        ((), (), 0.0, 1.0, {}),
        (SEATS, ("ghost",), 0.0, 1.0, {}),
        (("a", "a", "b"), ("a",), 0.0, 1.0, {}),
        (SEATS, SEATS[:2], 0.0, 1.0, {"min_quorum": 0}),
        (SEATS, SEATS[:2], 0.0, 1.0, {"seat_timeout_s": 0}),
        (SEATS, SEATS[:2], 0.0, 1.0, {"seat_timeout_s": True}),
        (SEATS, SEATS[:2], "0", 1.0, {}),
        (SEATS, SEATS[:2], 0.0, None, {}),
        ("product", ("product",), 0.0, 1.0, {}),
    ],
)
def test_malformed_input_fails_closed(seats, submitted, opened, now, options):
    verdict = evaluate_quorum(
        seats,
        submitted,
        opened,
        now,
        min_quorum=options.get("min_quorum", 2),
        seat_timeout_s=options.get("seat_timeout_s", 900),
    )
    assert verdict.advance is False
    assert verdict.reason_codes == (MALFORMED_QUORUM_INPUT,)
    assert verdict.absent == ()
