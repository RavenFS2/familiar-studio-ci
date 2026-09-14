"""Durable, atomic admission ownership across runners and server restarts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from omnigent.orchestration.wave_admission import (
    FAMILY_SEAT_LIMIT_REACHED,
    SCOPE_HELD_BY_RUNNING_SEAT,
    WAVE_SEAT_LIMIT_REACHED,
)
from omnigent.stores.admission_store import (
    AdmissionConflict,
    AdmissionStore,
    canonical_workspace_scope,
)


def _acquire(store: AdmissionStore, reservation_id: str, **overrides: object):
    values: dict[str, object] = {
        "reservation_id": reservation_id,
        "actor_session_id": "10000000000000000000000000000001",
        "seat_id": reservation_id,
        "agent_name": "worker",
        "provider_family": "openai",
        "provider_account": "subscription:openai",
        "workspace": r"C:\repo\feature",
        "project_id": None,
        "runner_id": "runner-a",
        "host_id": "20000000000000000000000000000001",
        "now": 1_000,
    }
    values.update(overrides)
    return store.acquire(**values)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"C:\Repo\Feature", "c:/repo/feature"),
        (r"C:/Repo/Feature/Child", "c:/repo/feature/child"),
        ("/srv/Repo/Feature", "/srv/Repo/Feature"),
    ],
)
def test_canonical_workspace_scope_preserves_anchor_and_normalizes_host_rules(
    raw: str, expected: str
) -> None:
    assert canonical_workspace_scope(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "relative/path",
        "/srv/../escape",
        "/srv//ambiguous",
        "/srv/back\\slash",
        r"C:\repo\..\x",
        r"C:\repo\\ambiguous",
    ],
)
def test_canonical_workspace_scope_rejects_ambiguous_or_escaping_paths(raw: str) -> None:
    with pytest.raises(ValueError):
        canonical_workspace_scope(raw)


def test_equal_and_nested_scopes_refuse_but_sibling_and_read_only_pass(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    first = _acquire(store, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    assert first.scope == "c:/repo/feature"

    for reservation_id, workspace in (
        ("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", r"C:\repo\feature"),
        ("cccccccccccccccccccccccccccccccc", r"C:\repo\feature\child"),
        ("dddddddddddddddddddddddddddddddd", r"C:\repo"),
    ):
        with pytest.raises(AdmissionConflict) as exc:
            _acquire(store, reservation_id, workspace=workspace)
        assert exc.value.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)
        assert exc.value.blocking_seats == ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",)

    sibling = _acquire(
        store,
        "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        workspace=r"C:\repo\other",
    )
    read_only = _acquire(
        store,
        "ffffffffffffffffffffffffffffffff",
        workspace=None,
    )
    assert sibling.scope == "c:/repo/other"
    assert read_only.scope is None


def test_posix_equal_and_nested_scopes_use_kernel_compatible_anchor(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    _acquire(
        store,
        "11111111111111111111111111111111",
        workspace="/srv/Repo/Feature",
    )
    with pytest.raises(AdmissionConflict) as exc:
        _acquire(
            store,
            "22222222222222222222222222222222",
            workspace="/srv/Repo/Feature/child",
        )
    assert exc.value.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)


def test_two_store_instances_racing_have_one_scope_winner(db_uri: str) -> None:
    first = AdmissionStore(db_uri)
    second = AdmissionStore(db_uri)
    barrier = Barrier(2)

    def attempt(store: AdmissionStore, reservation_id: str) -> bool:
        barrier.wait()
        try:
            _acquire(store, reservation_id)
        except AdmissionConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda pair: attempt(*pair),
                (
                    (first, "11111111111111111111111111111111"),
                    (second, "22222222222222222222222222222222"),
                ),
            )
        )
    assert sorted(outcomes) == [False, True]


def test_provider_and_host_ceilings_apply_only_when_declared(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    _acquire(store, "11111111111111111111111111111111", workspace=None)
    # No declaration means no invented provider/host limit.
    _acquire(store, "22222222222222222222222222222222", workspace=None)

    with pytest.raises(AdmissionConflict) as provider_exc:
        _acquire(
            store,
            "33333333333333333333333333333333",
            workspace=None,
            provider_limit=2,
        )
    assert provider_exc.value.reason_codes == (FAMILY_SEAT_LIMIT_REACHED,)

    with pytest.raises(AdmissionConflict) as host_exc:
        _acquire(
            store,
            "44444444444444444444444444444444",
            workspace=None,
            provider_account="subscription:other",
            host_limit=2,
        )
    assert host_exc.value.reason_codes == (WAVE_SEAT_LIMIT_REACHED,)


def test_bind_release_and_release_by_child_are_idempotent_and_durable(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    reservation_id = "11111111111111111111111111111111"
    child_id = "30000000000000000000000000000001"
    _acquire(store, reservation_id)

    bound = store.bind(
        reservation_id,
        child_session_id=child_id,
        actor_session_id="10000000000000000000000000000001",
        now=1_001,
    )
    assert bound.status == "bound"
    assert bound.child_session_id == child_id
    assert AdmissionStore(db_uri).get(reservation_id) == bound

    released = AdmissionStore(db_uri).release_by_child(
        child_id, reason="terminal:completed", now=1_002
    )
    assert released == 1
    assert store.release_by_child(child_id, reason="terminal:completed", now=1_003) == 0
    assert store.release(reservation_id, reason="duplicate", now=1_004).status == "released"


def test_restart_keeps_ambiguous_lease_and_expiry_releases_it(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    reservation_id = "11111111111111111111111111111111"
    _acquire(store, reservation_id, lease_seconds=10)

    reopened = AdmissionStore(db_uri)
    assert reopened.reconcile_expired(now=1_009) == 0
    with pytest.raises(AdmissionConflict):
        _acquire(
            reopened,
            "22222222222222222222222222222222",
            now=1_009,
        )
    assert reopened.reconcile_expired(now=1_011) == 1
    assert _acquire(
        reopened,
        "22222222222222222222222222222222",
        now=1_011,
    ).status == "pending"


def test_host_reconnect_releases_missing_runner_and_renews_live_runner(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    missing_id = "11111111111111111111111111111111"
    live_id = "22222222222222222222222222222222"
    ambiguous_id = "33333333333333333333333333333333"
    _acquire(store, missing_id, workspace=r"C:\repo\one", runner_id="missing")
    _acquire(store, live_id, workspace=r"C:\repo\two", runner_id="live")
    _acquire(store, ambiguous_id, workspace=r"C:\repo\three", runner_id=None)
    store.bind(
        live_id,
        child_session_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        actor_session_id="10000000000000000000000000000001",
        now=1_001,
    )

    result = store.reconcile_host(
        "20000000000000000000000000000001",
        live_runner_ids={"live"},
        now=1_100,
        lease_seconds=600,
    )
    assert result.released == 1
    assert result.renewed == 1
    assert store.get(missing_id).status == "released"
    assert store.get(live_id).lease_expires_at == 1_700
    assert store.get(ambiguous_id).status == "pending"
    assert store.get(ambiguous_id).lease_expires_at == 1_120


def test_startup_reconciliation_releases_only_proven_terminal_children(db_uri: str) -> None:
    store = AdmissionStore(db_uri)
    completed_id = "11111111111111111111111111111111"
    running_id = "22222222222222222222222222222222"
    ambiguous_id = "33333333333333333333333333333333"
    for reservation_id, child_id, workspace in (
        (completed_id, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", r"C:\repo\one"),
        (running_id, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", r"C:\repo\two"),
        (ambiguous_id, "cccccccccccccccccccccccccccccccc", r"C:\repo\three"),
    ):
        _acquire(store, reservation_id, workspace=workspace)
        store.bind(
            reservation_id,
            child_session_id=child_id,
            actor_session_id="10000000000000000000000000000001",
            now=1_001,
        )

    assert set(store.active_bound_child_ids(now=1_002)) == {
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "cccccccccccccccccccccccccccccccc",
    }
    assert (
        store.reconcile_terminal_children(
            {
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": "idle",
                "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": "running",
            },
            now=1_003,
        )
        == 1
    )
    assert store.get(completed_id).release_reason == "terminal_reconciled"
    assert store.get(running_id).status == "bound"
    assert store.get(ambiguous_id).status == "bound"
