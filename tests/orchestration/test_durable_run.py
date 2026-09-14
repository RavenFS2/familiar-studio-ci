"""Pure Temporal-as-idea reducer: replay, activity isolation, signals, timers."""

from __future__ import annotations

from omnigent.orchestration.durable_run import (
    DurableCommand,
    apply_command,
    empty_snapshot,
    reconcile,
    replay,
)


def _start():
    return apply_command(
        empty_snapshot(),
        DurableCommand(kind="start", payload={"run_id": "whocpa-w2", "goal": "publish map slice"}),
    ).snapshot


def test_start_then_replay_matches() -> None:
    snap = _start()
    assert snap.phase == "ready"
    assert replay(snap.history).phase == "ready"
    assert replay(snap.history).goal == "publish map slice"


def test_llm_is_activity_not_workflow_body() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(
            kind="schedule_activity",
            payload={"activity_id": "a1", "kind": "llm", "child_session_id": "abc"},
        ),
    )
    assert parked.accepted
    assert parked.snapshot.phase == "awaiting_activity"
    assert parked.snapshot.open_activity_kind == "llm"
    second = apply_command(
        parked.snapshot,
        DurableCommand(
            kind="schedule_activity",
            payload={"activity_id": "a2", "kind": "git"},
        ),
    )
    assert not second.accepted
    assert second.reason == "not_ready_for_activity"


def test_invalid_activity_kind_refused() -> None:
    snap = _start()
    decision = apply_command(
        snap,
        DurableCommand(
            kind="schedule_activity",
            payload={"activity_id": "a1", "kind": "workflow_llm"},
        ),
    )
    assert not decision.accepted
    assert decision.reason == "invalid_activity_kind"


def test_quota_timer_then_resume() -> None:
    snap = _start()
    waiting = apply_command(
        snap,
        DurableCommand(
            kind="set_timer",
            payload={"timer_id": "t-quota", "wake_reason": "anthropic cooldown", "wake_at": 1000},
        ),
    )
    assert waiting.snapshot.phase == "awaiting_timer"
    fired = apply_command(
        waiting.snapshot,
        DurableCommand(kind="fire_timer", payload={"timer_id": "t-quota"}),
    )
    assert fired.accepted
    assert fired.snapshot.phase == "ready"
    assert replay(fired.snapshot.history).phase == "ready"


def test_owner_signal_hold() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(kind="await_signal", payload={"name": "owner_push"}),
    )
    assert parked.snapshot.phase == "awaiting_signal"
    wrong = apply_command(
        parked.snapshot,
        DurableCommand(kind="signal", payload={"name": "other"}),
    )
    assert not wrong.accepted
    ok = apply_command(
        parked.snapshot,
        DurableCommand(kind="signal", payload={"name": "owner_push"}),
    )
    assert ok.snapshot.phase == "ready"


def test_terminal_is_immutable() -> None:
    snap = _start()
    done = apply_command(
        snap,
        DurableCommand(kind="complete", payload={"reason": "slice published"}),
    )
    assert done.snapshot.phase == "completed"
    again = apply_command(
        done.snapshot,
        DurableCommand(kind="schedule_activity", payload={"activity_id": "x", "kind": "git"}),
    )
    assert not again.accepted
    assert again.reason == "run_terminal"


def test_failed_activity_retries_with_backoff_then_reconcile() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(
            kind="schedule_activity",
            payload={
                "activity_id": "a1",
                "kind": "llm",
                "max_attempts": 3,
                "backoff_seconds": 10,
                "now": 100,
            },
        ),
    ).snapshot
    failed = apply_command(
        parked,
        DurableCommand(
            kind="fail_activity",
            payload={"activity_id": "a1", "error": "cooldown", "now": 100},
        ),
    )
    assert failed.snapshot.phase == "awaiting_retry"
    assert failed.snapshot.next_retry_at == 110
    assert reconcile(failed.snapshot, 109) is None
    due = reconcile(failed.snapshot, 110)
    assert due is not None and due.kind == "retry_activity"
    retried = apply_command(failed.snapshot, due)
    assert retried.snapshot.phase == "awaiting_activity"
    assert retried.snapshot.activity_attempt == 2


def test_heartbeat_timeout_reconciles_to_fail() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(
            kind="schedule_activity",
            payload={
                "activity_id": "a1",
                "kind": "llm",
                "heartbeat_timeout_seconds": 30,
                "now": 50,
            },
        ),
    ).snapshot
    apply_command(
        parked,
        DurableCommand(kind="heartbeat", payload={"activity_id": "a1", "at": 55}),
    )
    beating = apply_command(
        parked,
        DurableCommand(kind="heartbeat", payload={"activity_id": "a1", "at": 55}),
    ).snapshot
    assert reconcile(beating, 80) is None
    due = reconcile(beating, 86)
    assert due is not None and due.kind == "fail_activity"
    assert due.payload["error"] == "heartbeat_timeout"


def test_timer_reconcile_fires_when_due() -> None:
    snap = _start()
    waiting = apply_command(
        snap,
        DurableCommand(
            kind="set_timer",
            payload={"timer_id": "t1", "wake_reason": "sleep", "wake_at": 500},
        ),
    ).snapshot
    assert reconcile(waiting, 499) is None
    due = reconcile(waiting, 500)
    assert due is not None and due.kind == "fire_timer"


def test_signal_carries_payload() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(kind="await_signal", payload={"name": "owner_push"}),
    ).snapshot
    ok = apply_command(
        parked,
        DurableCommand(
            kind="signal",
            payload={"name": "owner_push", "payload": {"pr": True, "sha": "abc"}},
        ),
    )
    assert ok.snapshot.phase == "ready"
    assert ok.snapshot.last_signal_payload == {"pr": True, "sha": "abc"}


def test_child_workflow_and_continue_as_new() -> None:
    snap = _start()
    child = apply_command(
        snap,
        DurableCommand(kind="spawn_child", payload={"child_run_id": "child-1"}),
    )
    assert child.snapshot.phase == "awaiting_child"
    done = apply_command(
        child.snapshot,
        DurableCommand(kind="child_completed", payload={"child_run_id": "child-1"}),
    )
    assert done.snapshot.phase == "ready"
    cont = apply_command(
        done.snapshot,
        DurableCommand(kind="continue_as_new", payload={"new_run_id": "whocpa-w3"}),
    )
    assert cont.snapshot.phase == "completed"
    assert cont.snapshot.continued_as == "whocpa-w3"


def test_saga_compensates_after_failed_activity() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(kind="schedule_activity", payload={"activity_id": "write", "kind": "git"}),
    ).snapshot
    ok = apply_command(
        parked,
        DurableCommand(
            kind="complete_activity",
            payload={"activity_id": "write", "compensate_kind": "git"},
        ),
    ).snapshot
    parked2 = apply_command(
        ok,
        DurableCommand(kind="schedule_activity", payload={"activity_id": "push", "kind": "git"}),
    ).snapshot
    failed = apply_command(
        parked2,
        DurableCommand(
            kind="fail_activity",
            payload={"activity_id": "push", "error": "denied", "now": 1},
        ),
    )
    assert failed.snapshot.phase == "awaiting_compensate"
    assert failed.snapshot.compensations == (("write", "git"),)
    done = apply_command(failed.snapshot, DurableCommand(kind="compensate", payload={}))
    assert done.snapshot.phase == "failed"
    assert done.snapshot.compensations == ()


def test_cancel_open_activity() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(kind="schedule_activity", payload={"activity_id": "a1", "kind": "llm"}),
    ).snapshot
    cancelled = apply_command(parked, DurableCommand(kind="cancel", payload={}))
    assert cancelled.snapshot.phase == "failed"
    assert cancelled.snapshot.last_error == "cancelled"
    assert cancelled.snapshot.open_activity_id is None


def test_idempotency_key_rejects_duplicate_complete() -> None:
    snap = _start()
    parked = apply_command(
        snap,
        DurableCommand(
            kind="schedule_activity",
            payload={"activity_id": "a1", "kind": "git", "idempotency_key": "push-main"},
        ),
    ).snapshot
    done = apply_command(
        parked,
        DurableCommand(kind="complete_activity", payload={"activity_id": "a1"}),
    ).snapshot
    assert "push-main" in done.completed_idempotency_keys
    dup = apply_command(
        done,
        DurableCommand(
            kind="schedule_activity",
            payload={"activity_id": "a2", "kind": "git", "idempotency_key": "push-main"},
        ),
    )
    assert not dup.accepted
    assert dup.reason == "duplicate_idempotency"


def test_queue_and_version_on_start() -> None:
    snap = apply_command(
        empty_snapshot(),
        DurableCommand(
            kind="start",
            payload={
                "run_id": "r1",
                "goal": "g",
                "version": 2,
                "queue": "design",
                "priority": 9,
            },
        ),
    ).snapshot
    assert snap.version == 2
    assert snap.queue == "design"
    assert snap.priority == 9
