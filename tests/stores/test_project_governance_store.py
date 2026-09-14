"""Durable governance isolation, recovery and atomic optimistic updates."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.stores.project_governance_store import (
    GovernanceConflict,
    ProjectGovernanceStore,
)


def state(root="root", session="member"):
    return {
        "root_session_id": root,
        "revision": 0,
        "members": [{"id": "one", "session_id": session}],
    }


def test_reopen_and_workspace_isolation(tmp_path):
    uri = f"sqlite:///{tmp_path / 'governance.db'}"
    store = ProjectGovernanceStore(uri)
    with workspace_scope(42):
        store.create(state())
        assert ProjectGovernanceStore(uri).get_for_session("member") == state()
    assert store.get_for_session("root") is None


def test_compare_and_swap_has_one_winner(tmp_path):
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'race.db'}")
    store.create(state())

    def update(value):
        new = {**state(), "revision": 1, "value": value}
        try:
            store.save(new, expected_revision=0)
            return True
        except GovernanceConflict:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, ("a", "b"))) == [False, True]
    assert store.get_for_session("root")["revision"] == 1


def test_unique_bindings_and_failed_update_are_atomic(tmp_path):
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'bindings.db'}")
    store.create(state())
    store.create(state("other", "second"))
    conflicting = {**state(), "revision": 1, "members": [{"id": "one", "session_id": "second"}]}
    with pytest.raises(GovernanceConflict):
        store.save(conflicting, expected_revision=0)
    assert store.get_for_session("member") == state()
    assert store.get_for_session("second")["root_session_id"] == "other"


def test_replaced_session_stays_managed(tmp_path):
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'retired.db'}")
    store.create(state())
    changed = {**state(session="replacement"), "revision": 1}
    store.save(changed, expected_revision=0)
    assert store.get_for_session("member") == changed
    assert store.get_for_session("replacement") == changed
