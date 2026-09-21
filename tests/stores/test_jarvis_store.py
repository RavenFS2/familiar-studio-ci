"""Durable Jarvis identity, isolation, and bounded wake admission."""

from concurrent.futures import ThreadPoolExecutor

from omnigent.db.db_models import workspace_scope
from omnigent.stores.jarvis_store import JarvisStore


def test_discussion_reservations_concurrent_restart_owner_and_workspace_isolation(tmp_path):
    uri = f"sqlite:///{tmp_path / 'discussions.db'}"
    store = JarvisStore(uri)
    store.reserve("alice")

    def reserve(_):
        return store.reserve_discussion("alice", "key", title="A", host_id="host", workspace="/p")

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(reserve, range(4)))
    assert len(set(ids)) == 1
    sid = ids[0]
    store.activate_discussion("alice", sid)
    store.remember("alice", "private", session_id=sid)
    reopened = JarvisStore(uri)
    assert reopened.get_for_session("alice", sid)["memory"][0]["text"] == "private"
    store.reserve("bob")
    assert store.get_for_session("bob", sid) is None
    with workspace_scope(8):
        store.reserve("alice")
        assert store.get_for_session("alice", sid) is None
        assert reserve(None) != sid


def test_bootstrap_has_one_winner_and_persists(tmp_path):
    uri = f"sqlite:///{tmp_path / 'jarvis.db'}"
    store = JarvisStore(uri)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.reserve("alice"), range(4)))
    assert sum(created for _, created in results) == 1
    assert len({profile["session_id"] for profile, _ in results}) == 1
    assert JarvisStore(uri).get("alice") == results[0][0]
    assert store.get("bob") is None
    with workspace_scope(8):
        assert store.get("alice") is None
        other, _ = store.reserve("alice")
    assert other["session_id"] != results[0][0]["session_id"]


def test_memory_concurrent_appends_do_not_lose_updates(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'memory.db'}")
    store.reserve("alice")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: store.remember("alice", str(n)), range(8)))
    assert len(store.get("alice")["memory"]) == 8


def test_events_dedupe_restart_and_claim_atomically(tmp_path):
    uri = f"sqlite:///{tmp_path / 'events.db'}"
    store = JarvisStore(uri)
    store.reserve("alice")
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(
            pool.map(
                lambda _: store.enqueue(
                    "alice", "project", "incident", "failed", "Failed", now=10
                ),
                range(4),
            )
        )
    assert len(set(ids)) == 1
    reopened = JarvisStore(uri)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: reopened.claim("alice", now=10), range(2)))
    assert sum(item is not None for item in claims) == 1
    # Ambiguous admission is never blindly replayed after a server crash.
    reopened.recover(now=400)
    assert reopened.events("alice")[0]["status"] == "uncertain"
    assert reopened.claim("alice", now=400) is None


def test_offline_backoff_and_budget(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'offline.db'}")
    store.reserve("alice")
    store.enqueue("alice", "project", "incident", "failed", "Failed", now=0)
    for attempt, now in enumerate((0, 30, 90), 1):
        event = store.claim("alice", now=now)
        assert event["attempts"] == attempt
        store.finish("alice", event["id"], "offline", now=now)
        assert store.claim("alice", now=now) is None
    assert store.events("alice")[0]["status"] == "exhausted"
    assert store.claim("alice", now=10000) is None


def test_pause_and_acknowledgment_are_owner_scoped(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'pause.db'}")
    store.reserve("alice")
    event = store.enqueue("alice", "p", "one", "failed", "Failed", now=0)
    store.set_paused("alice", True)
    assert store.claim("alice", now=0) is None
    assert not store.acknowledge("bob", event)
    assert store.acknowledge("alice", event)
    store.set_paused("alice", False)
    assert store.claim("alice", now=1000) is None


def test_deferred_refunds_budget_and_coalesces_project_incidents(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'coalesced.db'}")
    store.reserve("alice")
    for n in range(3):
        store.enqueue("alice", "project", str(n), "changed", f"Change {n}", now=0)
    event = store.claim("alice", now=0)
    assert len(event["coalesced_ids"]) == 3
    assert "Change 0" in event["summary"] and "Change 2" in event["summary"]
    store.finish("alice", event["id"], "deferred", now=0, event_ids=event["coalesced_ids"])
    assert all(item["attempts"] == 0 for item in store.events("alice"))
    assert store.claim("alice", now=0) is None
    event = store.claim("alice", now=15)
    store.finish("alice", event["id"], "delivered", now=15, event_ids=event["coalesced_ids"])
    assert all(item["status"] == "delivered" for item in store.events("alice"))
