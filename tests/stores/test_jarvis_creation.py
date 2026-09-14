"""First ownership grant is atomic with its irreversible initialization marker."""

import pytest

from omnigent.db.db_models import SqlSessionPermission
from omnigent.stores.jarvis_store import JarvisStore


def test_first_grant_repairs_crash_but_revoked_grant_never_resurrects(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'authority.db'}")
    profile, _ = store.reserve("alice")
    sid = profile["session_id"]
    store.initialize_authority("alice", sid)
    with store._session("test_revoke") as session:
        grant = session.get(SqlSessionPermission, (0, "alice", sid))
        assert grant.level == 4
        session.delete(grant)
    with pytest.raises(PermissionError):
        store.initialize_authority("alice", sid)
    with store._session("test_absent") as session:
        assert session.get(SqlSessionPermission, (0, "alice", sid)) is None


def test_unreserved_session_cannot_receive_initial_authority(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'unreserved.db'}")
    store.reserve("alice")
    with pytest.raises(ValueError):
        store.initialize_authority("alice", "a" * 32)


def test_restart_recovers_abandoned_initial_dispatch_without_resending(tmp_path, monkeypatch):
    store = JarvisStore(f"sqlite:///{tmp_path / 'restart.db'}")
    store.reserve("alice")
    sid = "b" * 32
    store.track("alice", {"session_id": sid}, creation=True)
    monkeypatch.setattr("omnigent.stores.jarvis_store.time.time", lambda: 0)
    store.set_initial_dispatch("alice", sid, "dispatching", expected="not_sent")
    store.recover(now=400)
    assert store.creation_state("alice", sid)["initial_dispatch"] == "uncertain"
    assert len(store.events("alice")) == 1
    store.recover(now=500)
    assert len(store.events("alice")) == 1
