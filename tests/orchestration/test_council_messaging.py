"""Tests for the council peer-send admission kernel."""

from __future__ import annotations

from omnigent.orchestration.council_messaging import (
    ALLOWED,
    DENIED,
    DUPLICATE_MESSAGE,
    MALFORMED_SEND_INPUT,
    MALFORMED_SEND_POLICY,
    MESSAGE_TOO_LARGE,
    ROOT_ID_MISSING,
    ROUND_INDEX_INVALID,
    SENDER_CLOSED,
    SESSION_CAP_EXCEEDED,
    SESSION_ID_MISSING,
    STALE_SEND,
    TARGET_CLOSED,
    TARGET_IS_SELF,
    TARGET_OUT_OF_TREE,
    TURN_CAP_EXCEEDED,
    CouncilExchangeLedger,
    CouncilSendPolicy,
    CouncilSendRequest,
    SessionFacts,
    evaluate_council_send,
    new_exchange_ledger,
    record_allowed_send,
    reset_turn,
)


def _facts(
    session_id: str = "s-caller", root: str = "root-1", **overrides: object
) -> SessionFacts:
    base: dict[str, object] = {
        "session_id": session_id,
        "root_session_id": root,
        "closed": False,
    }
    base.update(overrides)
    return SessionFacts(**base)  # type: ignore[arg-type]


def _request(**overrides: object) -> CouncilSendRequest:
    base: dict[str, object] = {
        "caller": _facts("s-caller"),
        "target": _facts("s-target"),
        "round_index": 2,
        "message_chars": 500,
    }
    base.update(overrides)
    return CouncilSendRequest(**base)  # type: ignore[arg-type]


class TestAdmission:
    def test_sibling_in_same_tree_is_allowed(self) -> None:
        decision = evaluate_council_send(_request(), new_exchange_ledger(), CouncilSendPolicy())
        assert decision.outcome == ALLOWED
        assert decision.reason_codes == ()

    def test_self_send_denied(self) -> None:
        decision = evaluate_council_send(
            _request(target=_facts("s-caller")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert TARGET_IS_SELF in decision.reason_codes

    def test_cross_tree_target_denied(self) -> None:
        decision = evaluate_council_send(
            _request(target=_facts("s-target", root="root-2")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert TARGET_OUT_OF_TREE in decision.reason_codes

    def test_closed_target_denied(self) -> None:
        decision = evaluate_council_send(
            _request(target=_facts("s-target", closed=True)),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert TARGET_CLOSED in decision.reason_codes

    def test_missing_session_id_denied(self) -> None:
        decision = evaluate_council_send(
            _request(target=_facts("")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert SESSION_ID_MISSING in decision.reason_codes

    def test_missing_root_id_denied(self) -> None:
        decision = evaluate_council_send(
            _request(caller=_facts("s-caller", root="")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert ROOT_ID_MISSING in decision.reason_codes

    def test_both_roots_missing_is_not_a_tree_match(self) -> None:
        """Two empty roots must not be treated as 'same tree'."""
        decision = evaluate_council_send(
            _request(caller=_facts("s-caller", root=""), target=_facts("s-target", root="")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (ROOT_ID_MISSING,)
        assert TARGET_OUT_OF_TREE not in decision.reason_codes

    def test_whitespace_roots_are_missing_not_matching(self) -> None:
        decision = evaluate_council_send(
            _request(caller=_facts("s-caller", root="  "), target=_facts("s-target", root="  ")),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (ROOT_ID_MISSING,)

    def test_closed_caller_denied(self) -> None:
        decision = evaluate_council_send(
            _request(caller=_facts("s-caller", closed=True)),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (SENDER_CLOSED,)

    def test_round_index_must_be_positive(self) -> None:
        decision = evaluate_council_send(
            _request(round_index=0), new_exchange_ledger(), CouncilSendPolicy()
        )
        assert ROUND_INDEX_INVALID in decision.reason_codes

    def test_boolean_round_index_is_malformed(self) -> None:
        decision = evaluate_council_send(
            _request(round_index=True), new_exchange_ledger(), CouncilSendPolicy()
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_oversized_message_denied(self) -> None:
        decision = evaluate_council_send(
            _request(message_chars=999_999), new_exchange_ledger(), CouncilSendPolicy()
        )
        assert MESSAGE_TOO_LARGE in decision.reason_codes

    def test_malformed_input_fails_closed(self) -> None:
        decision = evaluate_council_send(None, None, None)  # type: ignore[arg-type]
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_non_bool_closed_is_malformed_not_open(self) -> None:
        """`closed=None` must not be coerced to 'open'."""
        decision = evaluate_council_send(
            _request(target=_facts("s-target", closed=None)),  # type: ignore[arg-type]
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_non_str_session_ids_are_malformed(self) -> None:
        bad = SessionFacts(session_id=1, root_session_id=9, closed=False)  # type: ignore[arg-type]
        decision = evaluate_council_send(
            _request(caller=bad), new_exchange_ledger(), CouncilSendPolicy()
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_negative_message_size_is_malformed(self) -> None:
        decision = evaluate_council_send(
            _request(message_chars=-1), new_exchange_ledger(), CouncilSendPolicy()
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_negative_ledger_counters_are_malformed(self) -> None:
        forged = CouncilExchangeLedger(turn_sends=-1, session_sends=0)
        decision = evaluate_council_send(_request(), forged, CouncilSendPolicy())
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_malformed_input_wins_over_malformed_policy(self) -> None:
        decision = evaluate_council_send(
            _request(round_index=True),  # type: ignore[arg-type]
            new_exchange_ledger(),
            CouncilSendPolicy(max_per_turn=0),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)


class TestCaps:
    def test_turn_cap_denies_after_limit(self) -> None:
        policy = CouncilSendPolicy(max_per_turn=3, max_per_session=24)
        ledger = new_exchange_ledger()
        for _ in range(3):
            decision = evaluate_council_send(_request(), ledger, policy)
            assert decision.outcome == ALLOWED
            ledger = record_allowed_send(ledger)
        decision = evaluate_council_send(_request(), ledger, policy)
        assert decision.outcome == DENIED
        assert TURN_CAP_EXCEEDED in decision.reason_codes

    def test_reset_turn_clears_turn_but_not_session_count(self) -> None:
        policy = CouncilSendPolicy(max_per_turn=1, max_per_session=2)
        ledger = record_allowed_send(new_exchange_ledger())
        assert evaluate_council_send(_request(), ledger, policy).outcome == DENIED
        ledger = reset_turn(ledger)
        assert evaluate_council_send(_request(), ledger, policy).outcome == ALLOWED
        ledger = record_allowed_send(ledger)
        ledger = reset_turn(ledger)
        decision = evaluate_council_send(_request(), ledger, policy)
        assert decision.outcome == DENIED
        assert SESSION_CAP_EXCEEDED in decision.reason_codes

    def test_ledger_is_immutable(self) -> None:
        ledger = new_exchange_ledger()
        record_allowed_send(ledger)
        assert ledger.turn_sends == 0
        assert ledger.session_sends == 0

    def test_non_positive_policy_cap_is_malformed_policy(self) -> None:
        decision = evaluate_council_send(
            _request(), new_exchange_ledger(), CouncilSendPolicy(max_per_turn=0)
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_SEND_POLICY,)

    def test_boolean_policy_cap_is_malformed_policy(self) -> None:
        decision = evaluate_council_send(
            _request(),
            new_exchange_ledger(),
            CouncilSendPolicy(max_per_session=True),  # type: ignore[arg-type]
        )
        assert decision.reason_codes == (MALFORMED_SEND_POLICY,)


class TestDeterminism:
    def test_equal_inputs_equal_decisions(self) -> None:
        request = _request()
        ledger = new_exchange_ledger()
        policy = CouncilSendPolicy()
        assert evaluate_council_send(request, ledger, policy) == evaluate_council_send(
            request, ledger, policy
        )

    def test_reason_codes_in_canonical_order(self) -> None:
        decision = evaluate_council_send(
            _request(
                caller=_facts("s-x", root="root-1"),
                target=_facts("s-x", root="root-2", closed=True),
                round_index=0,
            ),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (
            TARGET_IS_SELF,
            TARGET_OUT_OF_TREE,
            TARGET_CLOSED,
            ROUND_INDEX_INVALID,
        )

    def test_full_order_including_size_and_caps(self) -> None:
        policy = CouncilSendPolicy(max_per_turn=1, max_per_session=1, max_message_chars=10)
        exhausted = CouncilExchangeLedger(turn_sends=1, session_sends=1)
        decision = evaluate_council_send(
            _request(
                caller=_facts("s-x", root="root-1", closed=True),
                target=_facts("s-x", root="root-2", closed=True),
                round_index=0,
                message_chars=11,
            ),
            exhausted,
            policy,
        )
        assert decision.reason_codes == (
            TARGET_IS_SELF,
            TARGET_OUT_OF_TREE,
            SENDER_CLOSED,
            TARGET_CLOSED,
            ROUND_INDEX_INVALID,
            MESSAGE_TOO_LARGE,
            TURN_CAP_EXCEEDED,
            SESSION_CAP_EXCEEDED,
        )


class TestFreshness:
    """The cumora-style freshness/duplicate gate (yetone/cumora, MIT).

    A seat replying to a thread that moved on past what it has read is
    HELD (denied with ``STALE_SEND``) so it re-decides against the newer
    messages instead of talking past them; a verbatim duplicate of the
    latest exchange is refused outright. All facts are dispatch-gathered
    and optional — absent facts keep the legacy behavior bit-for-bit, so
    the existing dispatch adapter needs no change until it opts in.
    """

    def test_absent_freshness_facts_keep_legacy_behavior(self) -> None:
        decision = evaluate_council_send(_request(), new_exchange_ledger(), CouncilSendPolicy())
        assert decision.outcome == ALLOWED
        assert decision.reason_codes == ()

    def test_opaque_cursor_does_not_use_numeric_override(self) -> None:
        decision = evaluate_council_send(
            _request(
                target_thread_latest_item_id="msg_new",
                caller_seen_item_id="msg_old",
                target_thread_latest_seq=5,
                stale_override_seq=5,
            ),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (STALE_SEND,)

    def test_malformed_opaque_cursor_denies(self) -> None:
        decision = evaluate_council_send(
            _request(target_thread_latest_item_id=42),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_reply_behind_thread_is_held(self) -> None:
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=5, caller_seen_seq=3),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (STALE_SEND,)

    def test_reply_at_thread_head_is_allowed(self) -> None:
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=5, caller_seen_seq=5),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == ALLOWED

    def test_unknown_baseline_on_existing_thread_is_held(self) -> None:
        # Thread state exists but the caller has no read baseline —
        # fail closed: force a read before speaking (cumora treats a
        # missing baseline as zero).
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=2),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (STALE_SEND,)

    def test_first_exchange_is_allowed(self) -> None:
        # No thread yet (latest 0) and no baseline: nothing to be stale
        # against.
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=0),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == ALLOWED

    def test_sequence_bound_override_lifts_the_hold(self) -> None:
        # The caller explicitly acknowledges the exact thread head it
        # re-read — the cumora hold-token semantics.
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=5, caller_seen_seq=3, stale_override_seq=5),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == ALLOWED

    def test_pre_armed_override_does_not_lift_the_hold(self) -> None:
        # An override minted for an older head must not bypass newer
        # messages — sequence-bound means exactly-equal.
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=5, caller_seen_seq=3, stale_override_seq=4),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (STALE_SEND,)

    def test_verbatim_duplicate_is_refused(self) -> None:
        decision = evaluate_council_send(
            _request(duplicate_of_recent=True),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (DUPLICATE_MESSAGE,)

    def test_override_never_bypasses_the_duplicate_check(self) -> None:
        decision = evaluate_council_send(
            _request(
                target_thread_latest_seq=5,
                caller_seen_seq=3,
                stale_override_seq=5,
                duplicate_of_recent=True,
            ),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (DUPLICATE_MESSAGE,)

    def test_freshness_codes_sit_in_canonical_order(self) -> None:
        decision = evaluate_council_send(
            _request(
                round_index=0,
                message_chars=999_999,
                target_thread_latest_seq=5,
                caller_seen_seq=1,
                duplicate_of_recent=True,
            ),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (
            ROUND_INDEX_INVALID,
            STALE_SEND,
            DUPLICATE_MESSAGE,
            MESSAGE_TOO_LARGE,
        )

    def test_negative_sequence_is_malformed(self) -> None:
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=-1),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_boolean_sequence_is_malformed(self) -> None:
        decision = evaluate_council_send(
            _request(target_thread_latest_seq=True),  # type: ignore[arg-type]
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_non_bool_duplicate_flag_is_malformed(self) -> None:
        decision = evaluate_council_send(
            _request(duplicate_of_recent="yes"),  # type: ignore[arg-type]
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)

    def test_malformed_override_is_malformed_input(self) -> None:
        decision = evaluate_council_send(
            _request(
                target_thread_latest_seq=5,
                caller_seen_seq=3,
                stale_override_seq=-2,
            ),
            new_exchange_ledger(),
            CouncilSendPolicy(),
        )
        assert decision.reason_codes == (MALFORMED_SEND_INPUT,)
