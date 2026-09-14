"""Tests for the session live-state persistence chokepoint.

Covers ``omnigent.server.session_live_state``: writes are deduplicated,
ordered, and best-effort, and the pending-elicitations index drives the
persisted count through its hook. These writes are what let a replica
that does NOT hold a session's runner tunnel serve the sidebar's live
fields, so the contract under test is "every real transition reaches the
store exactly once".

Writes land on a background single-worker executor, so each test waits
on the observable effect (the recording store's captured writes) with a
short polling deadline — the same shape as the host-tunnel route tests'
``_wait_*`` helpers — rather than reaching into the module's executor.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.entities import DeliveryReceipt
from omnigent.orchestration.artifact_bound_delivery_gate import ArtifactRef, EvidenceRef
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state


def _wait_until(predicate, *, timeout_s: float = 10.0) -> None:
    """Poll until *predicate* holds or the deadline elapses.

    The live-state writes are applied on a background executor thread, so
    a test asserting on their effect must wait for that thread rather than
    read synchronously. Returning on timeout (instead of raising) lets the
    caller's own assertion produce the informative failure — including the
    "should NOT have happened" cases where the predicate never becomes
    true by design.

    A passing predicate returns immediately, so the ceiling is only hit on
    a genuine failure; it's set generously (not ~2s) so a loaded CI runner
    doesn't spuriously time out before the background worker drains.

    :param predicate: Zero-arg callable returning truthy when done.
    :param timeout_s: Max seconds to poll before giving up.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)


class _RecordingStore:
    """Conversation-store stand-in that records live-state writes."""

    def __init__(self) -> None:
        self.status_writes: list[tuple[str, str]] = []
        self.pending_writes: list[tuple[str, int]] = []
        self.touches: list[list[str]] = []
        self.clears: list[str] = []

    def set_session_live_status(self, conversation_id: str, status: str) -> None:
        self.status_writes.append((conversation_id, status))

    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        self.pending_writes.append((conversation_id, count))

    def touch_runner_liveness(self, runner_ids: list[str], now: int) -> None:
        del now
        self.touches.append(runner_ids)

    def clear_runner_liveness(self, runner_id: str) -> None:
        self.clears.append(runner_id)


@pytest.fixture()
def recording_store() -> _RecordingStore:
    """Wire a recording store into the module; unwire on teardown."""
    store = _RecordingStore()
    session_live_state.configure(store)  # type: ignore[arg-type]
    yield store
    session_live_state.configure(None)
    pending_elicitations.set_count_persist_hook(None)


def test_persist_live_status_dedupes_transitions(recording_store: _RecordingStore) -> None:
    """Only actual transitions reach the store; re-publishes are dropped.

    The SSE relay republishes statuses freely (e.g. a PTY watcher's
    repeated ``idle``); without dedupe every list tick would turn into
    row churn on the conversations table.
    """
    session_live_state.persist_live_status("conv_1", "running")
    session_live_state.persist_live_status("conv_1", "running")
    session_live_state.persist_live_status("conv_1", "idle")
    session_live_state.persist_live_status("conv_2", "idle")
    _wait_until(lambda: len(recording_store.status_writes) >= 3)
    assert recording_store.status_writes == [
        ("conv_1", "running"),
        ("conv_1", "idle"),
        ("conv_2", "idle"),
    ]


def test_pending_count_hook_persists_publish_and_resolve(
    recording_store: _RecordingStore,
) -> None:
    """The elicitation index drives the persisted count through its hook.

    A publish bumps the count, a duplicate publish of the same id does
    not (same count → deduped), and a resolve writes the decrement —
    including the direct-``resolve`` path the approval dispatch uses,
    which never flows through ``record_publish``.
    """
    pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)
    request = {"type": "response.elicitation_request", "elicitation_id": "elicit_1"}
    pending_elicitations.record_publish("conv_1", request)
    pending_elicitations.record_publish("conv_1", request)  # idempotent re-publish
    pending_elicitations.record_publish(
        "conv_1", {"type": "response.elicitation_request", "elicitation_id": "elicit_2"}
    )
    pending_elicitations.resolve("conv_1", "elicit_1")
    pending_elicitations.resolve("conv_1", "elicit_1")  # idempotent re-resolve
    pending_elicitations.resolve("conv_1", "elicit_2")
    _wait_until(lambda: len(recording_store.pending_writes) >= 4)
    assert recording_store.pending_writes == [
        ("conv_1", 1),
        ("conv_1", 2),
        ("conv_1", 1),
        ("conv_1", 0),
    ]


def test_runner_liveness_touch_and_clear_pass_through(
    recording_store: _RecordingStore,
) -> None:
    """Touches and clears reach the store; empty touch is a no-op."""
    session_live_state.touch_runner_liveness(["runner_a", "runner_b"])
    session_live_state.touch_runner_liveness([])
    session_live_state.clear_runner_liveness("runner_a")
    _wait_until(lambda: recording_store.touches and recording_store.clears)
    assert recording_store.touches == [["runner_a", "runner_b"]]
    assert recording_store.clears == ["runner_a"]


def test_unconfigured_module_is_a_no_op() -> None:
    """Without a wired store (runner process, most tests) nothing runs.

    No store means no executor work is enqueued; the calls simply return.
    """
    session_live_state.configure(None)
    session_live_state.persist_live_status("conv_1", "running")
    session_live_state.persist_pending_count("conv_1", 1)
    session_live_state.touch_runner_liveness(["runner_a"])
    session_live_state.clear_runner_liveness("runner_a")


def test_write_runs_in_callers_workspace_scope(recording_store: _RecordingStore) -> None:
    """The store write inherits the caller's ``workspace_scope``.

    The store filters every query on ``current_workspace_id()`` — a
    ``ContextVar`` the multi-tenant middleware binds per request. The
    write runs on a background ``ThreadPoolExecutor``; a bare
    ``submit`` would run it at the default workspace (0), so on a
    multi-tenant replica every ``WHERE workspace_id == …`` would match
    no rows and the whole mirror would silently no-op. Copying the
    caller's context (as ``_submit`` does) is what carries the bound
    workspace to the worker thread. This test binds a non-default
    workspace and asserts the write thread observes it.
    """
    from omnigent.db.db_models import current_workspace_id, workspace_scope

    seen: list[int] = []

    def _record_ws(conversation_id: str, status: str) -> None:
        del conversation_id, status
        seen.append(current_workspace_id())

    recording_store.set_session_live_status = _record_ws  # type: ignore[method-assign]

    with workspace_scope(4242):
        session_live_state.persist_live_status("conv_1", "running")
    # The scope is left BEFORE the worker runs (the ``with`` block is
    # already closed here), so a passing assertion proves the value was
    # captured at submit time rather than read live off the worker thread
    # (which is always at the default workspace).
    _wait_until(lambda: bool(seen))

    assert seen == [4242], "write thread did not observe the caller's bound workspace"


def test_dropped_write_evicts_dedupe_entry_for_retry() -> None:
    """A dropped best-effort write must not pin a stale dedupe entry.

    ``persist_live_status`` records the value in its dedupe cache before
    enqueueing the (best-effort) write. If that write is dropped, a later
    *identical* publish would be deduped away and the row would stay stale
    until a different value arrived. On failure the entry is evicted, so
    the next identical publish re-attempts the write.
    """
    calls: list[tuple[str, str]] = []

    class _FlakyStore(_RecordingStore):
        def set_session_live_status(self, conversation_id: str, status: str) -> None:
            calls.append((conversation_id, status))
            if len(calls) == 1:
                raise RuntimeError("boom")  # first attempt fails
            super().set_session_live_status(conversation_id, status)

    store = _FlakyStore()
    session_live_state.configure(store)  # type: ignore[arg-type]
    try:
        session_live_state.persist_live_status("conv_1", "running")
        # Wait for the EVICTION, not just the first call: the worker
        # appends to ``calls`` and only then runs the failure callback that
        # drops the dedupe entry. Gating the retry on "conv_1" leaving the
        # dedupe map (the exact contract under test) removes the race where
        # the second publish races the eviction and gets deduped away.
        _wait_until(lambda: "conv_1" not in session_live_state._last_status)
        assert "conv_1" not in session_live_state._last_status, "dropped write did not evict"

        # Same value again: without the eviction above this would dedupe to
        # a no-op; because the entry was cleared, the retry re-attempts.
        session_live_state.persist_live_status("conv_1", "running")
        _wait_until(lambda: bool(store.status_writes))
    finally:
        session_live_state.configure(None)

    assert calls == [("conv_1", "running"), ("conv_1", "running")]
    assert store.status_writes == [("conv_1", "running")], "retry never landed"


def test_unencodable_status_is_dropped_before_enqueue(
    recording_store: _RecordingStore,
) -> None:
    """A status the codec can't encode never reaches the store.

    ``SessionStatusEvent.status`` permits ``"launching"``, which the
    live-status codec (``SESSION_LIVE_STATUS``) can't encode, and the SSE
    relay forwards raw event statuses. Enqueueing it would make the store
    write raise, whose best-effort failure hook clears the dedupe entry, so
    every republish would re-attempt and re-warn. ``persist_live_status``
    instead drops an unknown status before the enqueue: no store write, and
    a later *known* status for the same session still persists normally.
    """
    session_live_state.persist_live_status("conv_1", "launching")  # unknown
    session_live_state.persist_live_status("conv_1", "launching")  # repeat, deduped
    session_live_state.persist_live_status("conv_1", "running")  # known → persists
    _wait_until(lambda: bool(recording_store.status_writes))

    # Only the encodable status was ever enqueued; "launching" never was.
    assert recording_store.status_writes == [("conv_1", "running")]


@dataclass
class _RunSnapshot:
    id: str = "run_1"
    scheduled_task_id: str = "task_1"
    conversation_id: str = "conv_1"
    scheduled_at: int = 1_800_000_000
    completion_contract: str = "transport.v1"
    task_contract_version: str = "a" * 64


def test_configure_accepts_and_wires_delivery_receipt_store() -> None:
    receipt_store = object()
    accepted = True
    try:
        session_live_state.configure(None, None, receipt_store)  # type: ignore[arg-type]
    except TypeError:
        accepted = False
    try:
        assert accepted, "configure rejected the delivery-receipt store argument"
        assert session_live_state._delivery_receipt_store is receipt_store
    finally:
        session_live_state.configure(None)


class _FakeScheduledTaskStore:
    """Scheduled-task-store stand-in recording lookup and conditional finalization."""

    def __init__(
        self,
        running_by_conv: dict[str, _RunSnapshot] | None = None,
        *,
        finalization_wins: bool = True,
    ) -> None:
        self._running_by_conv = running_by_conv or {}
        self.finalization_wins = finalization_wins
        self.lookup_calls: list[str] = []
        self.update_calls: list[tuple[str, str, str | None, str | None]] = []
        self.finalize_calls: list[dict[str, Any]] = []
        self.finalize_workspaces: list[int] = []
        self.lookup_workspaces: list[int] = []

    def get_running_run_by_conversation(self, conversation_id: str):  # type: ignore[no-untyped-def]
        from omnigent.db.db_models import current_workspace_id

        self.lookup_calls.append(conversation_id)
        self.lookup_workspaces.append(current_workspace_id())
        return self._running_by_conv.get(conversation_id)

    def update_run(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: int,
        error: str | None = None,
        error_code: str | None = None,
    ):  # type: ignore[no-untyped-def]
        self.update_calls.append((run_id, status, error, error_code))
        return type("_Run", (), {"id": run_id, "status": status})()

    def finalize_run(self, run_id: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        from omnigent.db.db_models import current_workspace_id

        self.finalize_calls.append({"run_id": run_id, **kwargs})
        self.finalize_workspaces.append(current_workspace_id())
        if not self.finalization_wins:
            return None
        for conversation_id, run in tuple(self._running_by_conv.items()):
            if run.id == run_id:
                self._running_by_conv.pop(conversation_id)
                return run
        return None


class _FakeDeliveryReceiptStore:
    def __init__(
        self,
        receipts: list[DeliveryReceipt] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.receipts = receipts or []
        self.error = error
        self.calls: list[str] = []
        self.workspaces: list[int] = []

    def list_for_parent(self, conversation_id: str) -> list[DeliveryReceipt]:
        from omnigent.db.db_models import current_workspace_id

        self.calls.append(conversation_id)
        self.workspaces.append(current_workspace_id())
        if self.error is not None:
            raise self.error
        return list(self.receipts)


def _receipt(
    *,
    receipt_id: str = "receipt_1",
    outcome: str = "READY_FOR_HUMAN_MERGE",
    reason_codes: tuple[str, ...] = (),
    request_fingerprint: str = "b" * 64,
) -> DeliveryReceipt:
    return DeliveryReceipt(
        id=receipt_id,
        parent_conversation_id="conv_1",
        implementer_conversation_id="impl_1",
        reviewer_conversation_id="review_1",
        implementer_agent="implementer",
        reviewer_agent="reviewer",
        implementer_model="gpt-5",
        reviewer_model="claude-sonnet",
        implementer_provider="openai",
        reviewer_provider="claude",
        outcome=outcome,
        reason_codes=reason_codes,
        candidate_digest="c" * 64,
        reviewed_candidate_digest="c" * 64,
        reviewed_target_digest="d" * 64,
        current_target_digest="d" * 64,
        verdict="APPROVE" if outcome == "READY_FOR_HUMAN_MERGE" else "CHANGES_REQUIRED",
        artifacts=(ArtifactRef(path="result.txt", sha256="e" * 64, size_bytes=1),),
        self_check_evidence=EvidenceRef(kind="command", reference="self-check", succeeded=True),
        review_evidence=EvidenceRef(kind="report", reference="review", succeeded=True),
        pre_tree_digest="f" * 64,
        post_tree_digest="f" * 64,
        request_fingerprint=request_fingerprint,
        created_at=1_800_000_001,
    )


def test_legacy_succeeded_hint_finalizes_accepted_without_receipts() -> None:
    sched = _FakeScheduledTaskStore({"conv_1": _RunSnapshot()})
    session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        _wait_until(lambda: bool(sched.finalize_calls))
    finally:
        session_live_state.configure(None)
    assert sched.lookup_calls == ["conv_1"]
    assert len(sched.finalize_calls) == 1
    finalized = sched.finalize_calls[0]
    assert finalized["run_id"] == "run_1"
    assert finalized["transport_error"] is None
    assert finalized["transport_error_code"] is None
    decision = finalized["decision"]
    assert decision.transport_outcome == "completed"
    assert decision.decision == "accepted"
    assert decision.reason_codes == ()


def test_governed_succeeded_hint_uses_one_ready_receipt() -> None:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    receipts = _FakeDeliveryReceiptStore([_receipt()])
    session_live_state.configure(_RecordingStore(), sched, receipts)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        _wait_until(lambda: bool(sched.finalize_calls))
    finally:
        session_live_state.configure(None)

    assert receipts.calls == ["conv_1"]
    assert len(sched.finalize_calls) == 1
    decision = sched.finalize_calls[0]["decision"]
    assert decision.transport_outcome == "completed"
    assert decision.decision == "accepted"
    assert decision.reason_codes == ()
    assert decision.delivery_receipt_id == "receipt_1"
    assert decision.delivery_request_fingerprint == "b" * 64


def _complete_governed(
    durable_receipts: list[DeliveryReceipt],
) -> tuple[_FakeScheduledTaskStore, _FakeDeliveryReceiptStore]:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    receipts = _FakeDeliveryReceiptStore(durable_receipts)
    session_live_state.configure(_RecordingStore(), sched, receipts)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        _wait_until(lambda: bool(sched.finalize_calls))
    finally:
        session_live_state.configure(None)
    return sched, receipts


def test_governed_not_ready_receipt_is_rejected_with_ordered_reasons() -> None:
    sched, receipts = _complete_governed(
        [
            _receipt(
                outcome="NOT_READY",
                reason_codes=("TARGET_DRIFT", "REVIEW_NOT_APPROVED"),
            )
        ]
    )

    assert receipts.calls == ["conv_1"]
    decision = sched.finalize_calls[0]["decision"]
    assert decision.decision == "rejected"
    assert decision.reason_codes == (
        "DELIVERY_NOT_READY",
        "TARGET_DRIFT",
        "REVIEW_NOT_APPROVED",
    )


def test_governed_missing_receipt_is_ambiguous() -> None:
    sched, receipts = _complete_governed([])

    assert receipts.calls == ["conv_1"]
    decision = sched.finalize_calls[0]["decision"]
    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MISSING_DELIVERY_RECEIPT",)


def test_governed_multiple_receipts_are_ambiguous() -> None:
    sched, receipts = _complete_governed(
        [
            _receipt(),
            _receipt(receipt_id="receipt_2", request_fingerprint="c" * 64),
        ]
    )

    assert receipts.calls == ["conv_1"]
    decision = sched.finalize_calls[0]["decision"]
    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("MULTIPLE_DELIVERY_RECEIPTS",)


def test_failed_hint_ignores_ready_receipt_and_preserves_transport_error() -> None:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    receipts = _FakeDeliveryReceiptStore([_receipt()])
    session_live_state.configure(_RecordingStore(), sched, receipts)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion(
            "conv_1", "failed", error_code="runner_disconnected", error="dropped"
        )
        _wait_until(lambda: bool(sched.finalize_calls))
    finally:
        session_live_state.configure(None)

    assert receipts.calls == []
    finalized = sched.finalize_calls[0]
    assert finalized["transport_error"] == "dropped"
    assert finalized["transport_error_code"] == "runner_disconnected"
    decision = finalized["decision"]
    assert decision.transport_outcome == "failed"
    assert decision.decision == "ambiguous"
    assert decision.reason_codes == ("TRANSPORT_FAILED",)
    assert decision.delivery_receipt_id is None


def test_receipt_store_exception_leaves_governed_run_running(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    receipts = _FakeDeliveryReceiptStore(error=RuntimeError("receipt db unavailable"))
    with caplog.at_level(logging.WARNING, logger=session_live_state.__name__):
        session_live_state.configure(_RecordingStore(), sched, receipts)  # type: ignore[arg-type]
        try:
            session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
            _wait_until(
                lambda: any(
                    "scheduled_run_completion" in record.getMessage() for record in caplog.records
                )
            )
        finally:
            session_live_state.configure(None)

    assert receipts.calls == ["conv_1"]
    assert sched.finalize_calls == []
    assert sched._running_by_conv["conv_1"].id == "run_1"


def test_missing_receipt_store_leaves_governed_run_running(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    with caplog.at_level(logging.WARNING, logger=session_live_state.__name__):
        session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
        try:
            session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
            _wait_until(
                lambda: any(
                    "scheduled_run_completion" in record.getMessage() for record in caplog.records
                )
            )
        finally:
            session_live_state.configure(None)

    assert sched.finalize_calls == []
    assert sched._running_by_conv["conv_1"].id == "run_1"


def test_scheduled_run_completion_noop_for_non_scheduled_conversation() -> None:
    """An interactive conversation has no running run → lookup only, no update.

    This is the common case: the hook fires on every terminal edge, and the
    cheap reverse lookup returning ``None`` keeps it a no-op for the vast
    majority of (non-scheduled) conversations.
    """
    sched = _FakeScheduledTaskStore({})  # no running runs
    session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion("conv_x", "succeeded")
        _wait_until(lambda: bool(sched.lookup_calls))
    finally:
        session_live_state.configure(None)
    assert sched.lookup_calls == ["conv_x"]
    assert sched.update_calls == []
    assert sched.finalize_calls == []


def test_duplicate_terminal_frames_finalize_at_most_once() -> None:
    sched = _FakeScheduledTaskStore({"conv_1": _RunSnapshot()})
    session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
    try:
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        _wait_until(lambda: len(sched.lookup_calls) == 2)
    finally:
        session_live_state.configure(None)

    assert sched.lookup_calls == ["conv_1", "conv_1"]
    assert len(sched.finalize_calls) == 1


def test_winning_finalization_emits_one_bounded_structured_decision_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sched = _FakeScheduledTaskStore({"conv_1": _RunSnapshot()})
    with caplog.at_level(logging.INFO, logger=session_live_state.__name__):
        session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
        try:
            session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
            _wait_until(
                lambda: any(
                    record.getMessage() == "scheduled run terminal decision"
                    for record in caplog.records
                ),
                timeout_s=1.0,
            )
        finally:
            session_live_state.configure(None)

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "scheduled run terminal decision"
    ]
    assert len(records) == 1
    record = records[0]
    expected_extras = {
        "workspace_id",
        "scheduled_task_id",
        "run_id",
        "conversation_id",
        "completion_contract",
        "task_contract_version",
        "transport_outcome",
        "task_decision",
        "decision_reason_codes",
        "decision_fingerprint",
        "delivery_receipt_id",
        "delivery_request_fingerprint",
        "finalization_won",
    }
    standard_keys = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
        "message",
        "asctime",
    }
    assert set(record.__dict__) - standard_keys == expected_extras
    assert record.workspace_id == 0
    assert record.scheduled_task_id == "task_1"
    assert record.run_id == "run_1"
    assert record.conversation_id == "conv_1"
    assert record.completion_contract == "transport.v1"
    assert record.task_contract_version == "a" * 64
    assert record.transport_outcome == "completed"
    assert record.task_decision == "accepted"
    assert record.decision_reason_codes == ()
    assert record.finalization_won is True
    for forbidden in ("prompt", "receipt_evidence", "credential", "transcript"):
        assert forbidden not in record.__dict__


def test_lost_finalization_race_logs_finalization_won_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot()},
        finalization_wins=False,
    )
    with caplog.at_level(logging.INFO, logger=session_live_state.__name__):
        session_live_state.configure(_RecordingStore(), sched)  # type: ignore[arg-type]
        try:
            session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
            _wait_until(
                lambda: any(
                    record.getMessage() == "scheduled run terminal decision"
                    for record in caplog.records
                )
            )
        finally:
            session_live_state.configure(None)

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "scheduled run terminal decision"
    ]
    assert len(records) == 1
    assert records[0].finalization_won is False
    assert sched._running_by_conv["conv_1"].id == "run_1"


def test_scheduled_run_completion_noop_without_scheduled_store() -> None:
    """With only a conversation store wired the hook is a pure no-op.

    ``configure(store)`` (no scheduled-task store) must not enqueue any work —
    the runner process and most tests never wire one.
    """
    session_live_state.configure(_RecordingStore())  # type: ignore[arg-type]
    try:
        # No scheduled store => returns before touching the executor.
        session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
    finally:
        session_live_state.configure(None)


def test_scheduled_run_completion_runs_in_callers_workspace_scope() -> None:
    """The lookup + update inherit the caller's ``workspace_scope``.

    Same contract as the live_status mirror: the store filters on
    ``current_workspace_id()``, so the hook's reverse lookup must resolve to
    the fired run's workspace. Bind a non-default workspace, leave the scope
    before the worker runs, and assert the write thread still observed it.
    """
    from omnigent.db.db_models import workspace_scope

    sched = _FakeScheduledTaskStore(
        {"conv_1": _RunSnapshot(completion_contract="delivery_receipt.v1")}
    )
    receipts = _FakeDeliveryReceiptStore([_receipt()])
    session_live_state.configure(_RecordingStore(), sched, receipts)  # type: ignore[arg-type]
    try:
        with workspace_scope(4242):
            session_live_state.persist_scheduled_run_completion("conv_1", "succeeded")
        _wait_until(lambda: bool(sched.finalize_calls))
    finally:
        session_live_state.configure(None)
    assert sched.lookup_workspaces == [4242]
    assert receipts.workspaces == [4242]
    assert sched.finalize_workspaces == [4242]


@pytest.mark.asyncio
async def test_liveness_pass_zeroes_pending_count_for_offline_runner() -> None:
    """A stale persisted pending count can't light a phantom inbox badge.

    Nothing decrements the persisted ``pending_elicitation_count`` when a
    runner/host/replica crashes with prompts parked, so the row can outlive
    the prompts it counts. The liveness pass (shared by ``GET /v1/sessions``
    and the ``/v1/sessions/updates`` watched-items fetch) zeroes the count on
    rows whose runner is offline — dead runner means dead prompts — while an
    online runner's count passes through untouched.
    """
    from omnigent.server.routes.sessions import SessionLiveness, _apply_liveness_to_items
    from omnigent.server.schemas import SessionListItem

    def _item(session_id: str) -> SessionListItem:
        return SessionListItem(
            id=session_id,
            agent_id="ag_1",
            status="idle",
            created_at=1,
            updated_at=1,
            pending_elicitations_count=3,
        )

    items = [_item("conv_dead"), _item("conv_live")]
    liveness = {
        "conv_dead": SessionLiveness(runner_online=False, host_online=True),
        "conv_live": SessionLiveness(runner_online=True, host_online=True),
    }

    await _apply_liveness_to_items(items, lambda ids: {i: liveness[i] for i in ids})

    assert [(i.runner_online, i.pending_elicitations_count) for i in items] == [
        (False, 0),
        (True, 3),
    ]
