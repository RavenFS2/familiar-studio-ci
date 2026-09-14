"""Emergency-stop tree lifecycle tests."""

from __future__ import annotations

import asyncio
import json
import signal
from dataclasses import replace
from typing import Any, cast

import httpx
import pytest
from fastapi import WebSocketException

from omnigent.db.utils import generate_agent_id
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server import emergency_stop as emergency_stop_module
from omnigent.server.emergency_stop import (
    _RETRY_VALUE,
    _STOPPED_VALUE,
    EMERGENCY_STOP_LABEL,
    EmergencyStopActiveError,
    EmergencyStopConfirmationError,
    EmergencyStopService,
    install_emergency_stop_signal_handler,
    require_tree_running,
)
from omnigent.server.routes.terminal_attach import _authorize_terminal_attach
from omnigent.spec import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def conversation_store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.mark.asyncio
async def test_repeated_stop_rechecks_its_own_latch_without_restarting(conversation_store):
    """An older success latch can conceal a live runner or stale durable work."""
    root = conversation_store.create_conversation()
    calls = []

    def stop(session_id):
        with pytest.raises(EmergencyStopActiveError):
            require_tree_running(conversation_store, session_id)
        calls.append(session_id)

    service = EmergencyStopService(conversation_store, stop_session=stop)
    await service.stop(root.id)
    repeated = await service.stop(root.id)
    assert calls == [root.id, root.id]
    assert repeated.stopped_conversation_ids == (root.id,)
    assert not repeated.incomplete


@pytest.mark.asyncio
async def test_stop_tree_latches_root_and_stops_every_descendant_leaf_first(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    child_a = conversation_store.create_conversation(parent_conversation_id=root.id, title="a")
    child_b = conversation_store.create_conversation(parent_conversation_id=root.id, title="b")
    grandchild = conversation_store.create_conversation(
        parent_conversation_id=child_a.id, title="nested"
    )
    stopped: list[str] = []

    service = EmergencyStopService(conversation_store, stop_session=stopped.append)
    result = await service.stop_tree(child_a.id)

    assert result.root_conversation_id == root.id
    assert set(result.stopped_conversation_ids) == {root.id, child_a.id, child_b.id, grandchild.id}
    assert stopped[-1] == root.id
    assert stopped.index(grandchild.id) < stopped.index(child_a.id)
    persisted_root = conversation_store.get_conversation(root.id)
    assert persisted_root is not None
    assert service.is_stopped(persisted_root)


@pytest.mark.asyncio
async def test_stop_tree_continues_after_runner_failure_and_can_retry(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    failing_child = conversation_store.create_conversation(
        parent_conversation_id=root.id, title="failing"
    )
    healthy_child = conversation_store.create_conversation(
        parent_conversation_id=root.id, title="healthy"
    )
    attempts: list[str] = []

    def flaky_stop(session_id: str) -> None:
        attempts.append(session_id)
        if session_id == failing_child.id and attempts.count(session_id) == 1:
            raise RuntimeError("runner unavailable")

    service = EmergencyStopService(conversation_store, stop_session=flaky_stop)
    first = await service.stop_tree(root.id)

    assert first.failed_conversation_ids == (failing_child.id,)
    assert healthy_child.id in first.stopped_conversation_ids
    assert root.id in first.stopped_conversation_ids
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(root.id)

    second = await service.stop_tree(root.id)

    assert second.failed_conversation_ids == ()
    assert failing_child.id in second.stopped_conversation_ids
    restarted = await service.restart_tree(root.id, confirmed=True)
    assert restarted.root_conversation_id == root.id


@pytest.mark.asyncio
async def test_stop_tree_drains_child_created_during_first_pass(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    first_child = conversation_store.create_conversation(
        parent_conversation_id=root.id, title="first"
    )
    stopped: list[str] = []
    late_child_id: str | None = None

    def stop_and_spawn(session_id: str) -> None:
        nonlocal late_child_id
        stopped.append(session_id)
        if session_id == first_child.id and late_child_id is None:
            late_child_id = conversation_store.create_conversation(
                parent_conversation_id=root.id, title="late"
            ).id

    result = await EmergencyStopService(conversation_store, stop_session=stop_and_spawn).stop_tree(
        root.id
    )

    assert late_child_id is not None
    assert late_child_id in stopped
    assert late_child_id in result.stopped_conversation_ids


@pytest.mark.asyncio
async def test_stopped_tree_rejects_attach_until_confirmed_restart(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)

    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(child.id)
    with pytest.raises(EmergencyStopConfirmationError):
        await service.restart_tree(child.id, confirmed=False)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(root.id)

    restart = await service.restart_tree(child.id, confirmed=True)

    assert restart.root_conversation_id == root.id
    service.require_tree_running(child.id)


@pytest.mark.asyncio
async def test_restart_waits_until_stop_tree_finishes(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_stop(_session_id: str) -> None:
        entered.set()
        await release.wait()

    service = EmergencyStopService(conversation_store, stop_session=blocking_stop)
    stop_task = asyncio.create_task(service.stop_tree(root.id))
    await entered.wait()
    with pytest.raises(EmergencyStopConfirmationError):
        await service.restart_tree(root.id, confirmed=True)

    release.set()
    await stop_task
    await service.restart_tree(root.id, confirmed=True)
    service.require_tree_running(root.id)


@pytest.mark.asyncio
async def test_stopped_tree_rejects_terminal_attach(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation()
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)

    with pytest.raises(WebSocketException) as exc_info:
        await _authorize_terminal_attach(
            cast(Any, object()),
            session_id=root.id,
            read_only=False,
            auth_provider=None,
            permission_store=None,
            conversation_store=conversation_store,
        )

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_unknown_terminal_attach_closes_cleanly_in_single_user_mode(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    with pytest.raises(WebSocketException) as exc_info:
        await _authorize_terminal_attach(
            cast(Any, object()),
            session_id="0" * 32,
            read_only=False,
            auth_provider=None,
            permission_store=None,
            conversation_store=conversation_store,
        )

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_emergency_restart_tool_requires_and_forwards_confirmation() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/policies/evaluate"):
            event = json.loads(request.content)["event"]
            return httpx.Response(
                200, json={"result": "POLICY_ACTION_ALLOW", "data": event["data"]["result"]}
            )
        requests.append(request)
        return httpx.Response(200, json={"root_session_id": "root", "restarted": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        output = await execute_tool(
            tool_name="sys_emergency_restart",
            arguments=json.dumps({"confirmed": True}),
            agent_spec=AgentSpec(spec_version=1, spawn=True),
            server_client=client,
            conversation_id="current",
        )

    assert json.loads(output).get("restarted") is True, output
    assert requests[0].url.path == "/v1/sessions/current/emergency-restart"
    assert json.loads(requests[0].content) == {"confirmed": True}


def test_emergency_stop_signal_uses_shared_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[tuple[signal.Signals, object]] = []
    stopped: list[bool] = []
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.append((sig, handler)))

    registered = install_emergency_stop_signal_handler(lambda: stopped.append(True))
    expected = getattr(signal, "SIGUSR2", None)
    assert registered == expected
    if expected is None:
        assert installed == [] and stopped == []
        return
    handler = installed[0][1]
    assert callable(handler)
    handler(expected, None)
    assert stopped == [True]


# ── Latch durability across a broken / shifting lineage ──────────

_MISSING_ID = "f" * 32


def _set_lineage(db_uri: str, conversation_id: str, *, parent_id: str, root_id: str) -> None:
    """
    Rewrite one conversation's parent and root pointers.

    Seeds the dangling-lineage shape the stores really hand out — a
    sub-agent registered by a runner whose parent row was never
    persisted, or a parent not visible to this store — which
    ``delete_conversation`` cannot produce because it removes the whole
    subtree (root plus child) together. Also used to re-attach a
    lineage, modelling a root row that shows up after the fact.

    Goes through the ORM rather than raw SQL: ``conversations.id`` is a
    binary UUID column behind a type decorator, so a hex-string
    predicate matches no row.

    :param db_uri: Database URI backing the store under test.
    :param conversation_id: Conversation whose lineage is rewritten.
    :param parent_id: New ``parent_conversation_id``.
    :param root_id: New ``root_conversation_id``.
    """
    from sqlalchemy.orm import Session as _Session

    from omnigent.db.db_models import SqlConversation, current_workspace_id
    from omnigent.db.utils import get_or_create_engine

    with _Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlConversation, (current_workspace_id(), conversation_id))
        assert row is not None
        row.parent_conversation_id = parent_id
        row.root_conversation_id = root_id
        session.commit()


class _StoreWithHiddenRow:
    """
    Conversation-store proxy that hides exactly one row from lookups.

    Models an ancestor that is momentarily unreadable — replica lag, a
    workspace-visibility flip, a half-restored dump — which must not be
    confused with a row that is permanently gone: the first has to stay
    fail-closed, the second has to stay usable.
    """

    def __init__(self, store: SqlAlchemyConversationStore, hidden_id: str) -> None:
        """Wrap *store*, making *hidden_id* unresolvable."""
        self._store = store
        self._hidden_id = hidden_id

    def get_conversation(self, conversation_id: str) -> Any:
        """Return the row, or ``None`` for the hidden id."""
        if conversation_id == self._hidden_id:
            return None
        return self._store.get_conversation(conversation_id)

    def __getattr__(self, name: str) -> Any:
        """Delegate every other store call to the wrapped store."""
        return getattr(self._store, name)


def _orphaned_child_tree(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> tuple[Any, Any, Any]:
    """
    Build ``root -> child -> grandchild`` and orphan *child*'s lineage.

    :returns: ``(root, child, grandchild)``. ``child`` points at a
        nonexistent parent/root, so the reachable subtree is
        ``child -> grandchild``; ``grandchild`` still points its own
        lineage at ``child``.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    grandchild = conversation_store.create_conversation(
        parent_conversation_id=child.id, title="nested"
    )
    _set_lineage(db_uri, child.id, parent_id=_MISSING_ID, root_id=_MISSING_ID)
    assert conversation_store.get_conversation(_MISSING_ID) is None
    return root, child, grandchild


@pytest.mark.asyncio
async def test_absent_lineage_carries_no_latch_and_leaves_session_usable(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A session whose ancestor rows are gone is not treated as stopped.

    The latch is a label on a conversation row, so a lineage pointing at
    rows that do not exist can never carry one. Reading that as "stopped"
    bricked the session permanently: every user message and terminal
    attach 409'd, and no restart could clear it because the restart
    resolved the same missing row.
    """
    _root, child, grandchild = _orphaned_child_tree(conversation_store, db_uri)

    require_tree_running(conversation_store, child.id)
    require_tree_running(conversation_store, grandchild.id)


@pytest.mark.asyncio
async def test_stopping_an_orphaned_child_blocks_it_and_every_descendant(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A fallback latch covers the whole reachable subtree.

    The stop latches ``child`` because its own root row is absent, while
    ``grandchild`` still points its ``root_conversation_id`` at the
    original root. A guard that resolved the latch from that pointer read
    an unlatched row and let the descendant keep working — the stop
    stopped its runner but never blocked it.
    """
    root, child, grandchild = _orphaned_child_tree(conversation_store, db_uri)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    result = await service.stop_tree(child.id)

    assert result.root_conversation_id == child.id
    assert stopped == [grandchild.id, child.id]
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(child.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(grandchild.id)
    # The untouched original root keeps running: the fallback latch
    # scopes to the reachable subtree, it does not leak upwards.
    service.require_tree_running(root.id)

    restart = await service.restart_tree(grandchild.id, confirmed=True)

    assert restart.root_conversation_id == child.id
    service.require_tree_running(child.id)
    service.require_tree_running(grandchild.id)


@pytest.mark.asyncio
async def test_message_and_attach_paths_reject_a_stopped_descendant(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The two call sites a stopped descendant reaches both fail closed.

    ``require_tree_running`` gates the user-message route and
    ``_authorize_terminal_attach`` gates the terminal WebSocket, so a
    grandchild of a stopped root must be refused by both — not just by
    the row the stop was aimed at.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    grandchild = conversation_store.create_conversation(
        parent_conversation_id=child.id, title="nested"
    )
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)

    with pytest.raises(EmergencyStopActiveError):
        require_tree_running(conversation_store, grandchild.id)
    with pytest.raises(WebSocketException) as exc_info:
        await _authorize_terminal_attach(
            cast(Any, object()),
            session_id=grandchild.id,
            read_only=False,
            auth_provider=None,
            permission_store=None,
            conversation_store=conversation_store,
        )

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_stopped_ancestor_that_turns_unreadable_still_blocks_its_child(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A latch is not lost when its holder becomes momentarily invisible.

    Deriving the latch from the root row on every call meant a lookup
    that transiently returned nothing flipped a stopped tree back to
    running — a fail-open the operator cannot see. The stop stamps every
    member, so the child keeps refusing work from its own row while the
    stopped ancestor is unreadable.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)
    hiding_root = cast(Any, _StoreWithHiddenRow(conversation_store, root.id))

    assert hiding_root.get_conversation(root.id) is None
    with pytest.raises(EmergencyStopActiveError):
        require_tree_running(hiding_root, child.id)


@pytest.mark.asyncio
async def test_unreadable_ancestor_is_told_apart_from_a_never_latched_one(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An unresolvable ancestor only blocks when a latch was really set.

    Same unreadable-ancestor shape as above with no stop in between: the
    guard must not invent a latch out of a failed lookup, or every
    sub-agent whose parent row is missing would be unusable.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    hiding_root = cast(Any, _StoreWithHiddenRow(conversation_store, root.id))

    require_tree_running(hiding_root, child.id)
    require_tree_running(conversation_store, root.id)


@pytest.mark.asyncio
async def test_fallback_latch_survives_its_root_row_appearing_later(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A latch does not evaporate when the lineage is re-attached.

    The stop latched ``child`` while its parent was unresolvable. Once
    that parent resolves again, re-deriving the holder from the current
    pointer found the (unlatched) root and let the stopped child run.
    The stamped latch is still there, so the child stays blocked and one
    confirmed restart clears it.
    """
    root, child, grandchild = _orphaned_child_tree(conversation_store, db_uri)
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(child.id)

    _set_lineage(db_uri, child.id, parent_id=root.id, root_id=root.id)
    reattached = conversation_store.get_conversation(child.id)
    assert reattached is not None and reattached.root_conversation_id == root.id
    persisted_root = conversation_store.get_conversation(root.id)
    assert persisted_root is not None and not service.is_stopped(persisted_root)

    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(child.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(grandchild.id)

    await service.restart_tree(child.id, confirmed=True)

    service.require_tree_running(child.id)
    service.require_tree_running(grandchild.id)


@pytest.mark.asyncio
async def test_one_confirmed_restart_clears_conflicting_self_and_root_latches(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """Two latches covering one session are cleared by a single restart.

    A fallback latch on ``child`` and a separate latch on the re-attached
    ``root`` both block ``child``. Clearing only the resolved authority
    left the narrower one standing, and no later call could reach it: the
    next restart resolved the root again, found it already clear, and
    refused — leaving the session blocked forever.
    """
    root, child, grandchild = _orphaned_child_tree(conversation_store, db_uri)
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(child.id)
    _set_lineage(db_uri, child.id, parent_id=root.id, root_id=root.id)
    conversation_store.set_labels(root.id, {EMERGENCY_STOP_LABEL: _STOPPED_VALUE})

    restart = await service.restart_tree(child.id, confirmed=True)

    assert restart.root_conversation_id == root.id
    for session_id in (root.id, child.id, grandchild.id):
        service.require_tree_running(session_id)
        persisted = conversation_store.get_conversation(session_id)
        assert persisted is not None and not service.is_stopped(persisted)


# ── Latch integrity under corrupt lineage, write failure, and siblings ──


class _StoreWithFailingLatchWrite:
    """
    Conversation-store proxy whose latch write fails for one row.

    Models a latch stamp that cannot land mid-drain — the row was
    deleted, or the store/transaction errored — which must not stop the
    drain from latching the members that come after it.
    """

    def __init__(self, store: SqlAlchemyConversationStore, failing_id: str) -> None:
        """Wrap *store*, raising on any label write to *failing_id*."""
        self._store = store
        self._failing_id = failing_id

    def compare_and_set_label(
        self,
        conversation_id: str,
        key: str,
        expected: set[str | None],
        value: str | None,
    ) -> bool:
        """Write the label, or raise when it targets the failing row."""
        if conversation_id == self._failing_id:
            raise RuntimeError("label write failed")
        return self._store.compare_and_set_label(conversation_id, key, expected, value)

    def __getattr__(self, name: str) -> Any:
        """Delegate every other store call to the wrapped store."""
        return getattr(self._store, name)


@pytest.mark.asyncio
async def test_lineage_hop_limit_refuses_to_call_a_deep_tree_running(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lineage too deep to walk fails closed, not open.

    The walk is bounded so a corrupt parent chain cannot turn one guard
    call into an unbounded store walk. Stopping at the bound and then
    reading "no latch encountered" as *running* would be a fail-open on
    exactly the corrupt tree most likely to need stopping: a latch above
    the cutoff would never be seen. The bound must instead mean "cannot
    verify", and a restart must not claim to have freed a tree whose
    ancestors it could not read either.
    """
    monkeypatch.setattr(emergency_stop_module, "_MAX_LINEAGE_HOPS", 1)
    root = conversation_store.create_conversation()
    middle = conversation_store.create_conversation(parent_conversation_id=root.id, title="mid")
    leaf = conversation_store.create_conversation(parent_conversation_id=middle.id, title="leaf")
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    conversation_store.set_labels(root.id, {EMERGENCY_STOP_LABEL: _STOPPED_VALUE})

    # One hop reaches `middle` and stops there, so the latch on `root` is
    # never read — the guard must refuse rather than allow.
    with pytest.raises(EmergencyStopActiveError) as guard_error:
        require_tree_running(conversation_store, leaf.id)
    with pytest.raises(EmergencyStopActiveError):
        await service.restart_tree(leaf.id, confirmed=True)

    assert "refusing to treat the tree as running" in str(guard_error.value)


@pytest.mark.asyncio
async def test_latch_write_failure_mid_drain_still_latches_later_members(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """One failed latch stamp must not strand the rest of the tree.

    The stamp runs for every member the drain touches, including one
    whose runner stop failed. A stamp that raises — deleted row, store
    error — used to escape the drain loop and abort it, leaving every
    remaining member both un-stopped and unlatched: the exact fail-open
    the per-member latch exists to close. The failure is recorded by
    leaving the tree in ``retry`` (a re-runnable stop) instead.
    """
    root = conversation_store.create_conversation()
    child_a = conversation_store.create_conversation(parent_conversation_id=root.id, title="a")
    child_b = conversation_store.create_conversation(parent_conversation_id=root.id, title="b")
    stopped: list[str] = []
    service = EmergencyStopService(
        cast(Any, _StoreWithFailingLatchWrite(conversation_store, child_a.id)),
        stop_session=stopped.append,
    )

    result = await service.stop_tree(root.id)

    # Every member was drained: the raise did not abort the loop.
    assert set(stopped) == {root.id, child_a.id, child_b.id}
    assert set(result.stopped_conversation_ids) == {root.id, child_a.id, child_b.id}
    # The member after the failure still carries its own latch.
    latched_sibling = conversation_store.get_conversation(child_b.id)
    assert latched_sibling is not None and service.is_stopped(latched_sibling)
    # The unstamped member is still refused (via its latched ancestor),
    # and the tree records the incomplete stop as re-runnable.
    with pytest.raises(EmergencyStopActiveError):
        require_tree_running(conversation_store, child_a.id)
    persisted_root = conversation_store.get_conversation(root.id)
    assert persisted_root is not None
    assert persisted_root.labels[EMERGENCY_STOP_LABEL].startswith(_RETRY_VALUE)
    assert result.incomplete is True


@pytest.mark.asyncio
async def test_restart_leaves_an_unrelated_subtrees_own_stop_latched(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A confirmed restart lifts its own stop, not a sibling's.

    ``sibling`` is stopped on its own while orphaned, then reattaches
    under ``root``, which is later stopped separately. Restarting
    through ``child`` resolves ``root`` as the authority and sweeps its
    subtree — which now contains ``sibling``. Without provenance on each
    member's latch that sweep silently resumed a subtree nobody asked to
    resume. Only latches stamped by the stop being lifted may be
    cleared.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    sibling = conversation_store.create_conversation(
        parent_conversation_id=root.id, title="sibling"
    )
    nested = conversation_store.create_conversation(
        parent_conversation_id=sibling.id, title="nested"
    )
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    # `sibling` is stopped on its own: orphan its lineage so the stop
    # latches `sibling` itself, then reattach it under `root`.
    _set_lineage(db_uri, sibling.id, parent_id=_MISSING_ID, root_id=_MISSING_ID)
    sibling_stop = await service.stop_tree(sibling.id)
    assert sibling_stop.root_conversation_id == sibling.id
    _set_lineage(db_uri, sibling.id, parent_id=root.id, root_id=root.id)
    # A separate, later stop of the whole tree.
    root_stop = await service.stop_tree(root.id)
    assert root_stop.root_conversation_id == root.id

    restart = await service.restart_tree(child.id, confirmed=True)

    assert restart.root_conversation_id == root.id
    # The tree stop is lifted...
    service.require_tree_running(root.id)
    service.require_tree_running(child.id)
    # ...while the sibling's own stop still stands, unchanged.
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(sibling.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(nested.id)
    # And it remains independently restartable.
    sibling_restart = await service.restart_tree(sibling.id, confirmed=True)
    assert sibling_restart.root_conversation_id == sibling.id
    service.require_tree_running(sibling.id)
    service.require_tree_running(nested.id)


@pytest.mark.asyncio
async def test_parent_cycle_does_not_hang_the_subtree_walk(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A corrupted parent cycle must not spin the subtree walk forever.

    ``_tree_levels`` descends by parent id, so a cycle (``a -> b -> a``)
    made it enumerate generations without end, hanging every stop and
    restart that touched the tree. It carries the same cycle guard as
    the lineage walk.
    """
    first = conversation_store.create_conversation(title="first")
    second = conversation_store.create_conversation(
        parent_conversation_id=first.id, title="second"
    )
    _set_lineage(db_uri, first.id, parent_id=second.id, root_id=first.id)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    result = await service.stop_tree(first.id)

    assert set(stopped) == {first.id, second.id}
    assert set(result.stopped_conversation_ids) == {first.id, second.id}
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(first.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(second.id)
    # The cycle keeps the lineage unverifiable, so the latch is not
    # liftable either — a restart that cannot read the whole chain must
    # not claim to have freed it. It fails fast rather than spinning.
    with pytest.raises(EmergencyStopActiveError):
        await service.restart_tree(first.id, confirmed=True)


# ── Forged provenance, stale generations, honest truncation ──────


class _StoreServingStaleLatch:
    """
    Conversation-store proxy that reads one stale latch value.

    Models a restart that resolved the tree, then lost the race: by the
    time it writes, the latch it read has been cleared and re-set by a
    newer stop. Reads come from the snapshot; writes go to the real
    store, so a compare-and-set against the stale value must fail.
    """

    def __init__(self, store: SqlAlchemyConversationStore, stale: dict[str, str]) -> None:
        """Wrap *store*, serving *stale* ``{conversation_id: latch}`` on read."""
        self._store = store
        self._stale = stale

    def get_conversation(self, conversation_id: str) -> Any:
        """Return the row with its stale latch value patched back in."""
        row = self._store.get_conversation(conversation_id)
        if row is None or conversation_id not in self._stale:
            return row
        labels = dict(row.labels)
        labels[EMERGENCY_STOP_LABEL] = self._stale[conversation_id]
        return replace(row, labels=labels)

    def __getattr__(self, name: str) -> Any:
        """Delegate every other store call to the wrapped store."""
        return getattr(self._store, name)


async def test_label_patch_cannot_write_the_emergency_stop_latch(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """The latch key is not writable through the public label API.

    The latch is the entire enforcement surface of a tree stop — the
    message, spawn, and attach guards read this one key. Leaving it
    client-writable let a session owner clear a stop an operator set, or
    forge the provenance the restart sweep trusts. Only the
    emergency-stop endpoints may write it.
    """
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="latch-agent", bundle_location="test:///bundle")
    session_id = conversation_store.create_conversation(agent_id=agent_id).id

    for forged in (_STOPPED_VALUE, f"{_STOPPED_VALUE}:{'a' * 32}:{'b' * 32}", ""):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {EMERGENCY_STOP_LABEL: forged}},
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400, resp.text
        persisted = conversation_store.get_conversation(session_id)
        assert persisted is not None
        assert EMERGENCY_STOP_LABEL not in persisted.labels


@pytest.mark.asyncio
async def test_forged_provenance_cannot_restart_another_sessions_tree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Naming a victim as your latch's authority must not lift its stop.

    The restart sweep clears the members a stop stamped, which it reads
    off each row's latch value. If that recorded authority were trusted
    as written, a caller able to set the label on their OWN session could
    name a victim's session as its authority and have a confirmed restart
    on their own tree clear the victim's latch — no access check on the
    victim anywhere in the path. A recorded authority is honoured only
    when it really is an ancestor-or-self of the target being restarted.
    """
    victim_root = conversation_store.create_conversation(title="victim")
    victim_child = conversation_store.create_conversation(
        parent_conversation_id=victim_root.id, title="victim-child"
    )
    attacker = conversation_store.create_conversation(title="attacker")
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(victim_root.id)
    victim_latch = conversation_store.get_conversation(victim_root.id)
    assert victim_latch is not None
    # The attacker's own row claims the victim's tree as its authority,
    # in both the exact-value and wildcard-claim shapes.
    for forged_authority in (
        victim_latch.labels[EMERGENCY_STOP_LABEL],
        f"{_STOPPED_VALUE}:{victim_root.id}:{'f' * 32}",
    ):
        conversation_store.set_labels(attacker.id, {EMERGENCY_STOP_LABEL: forged_authority})

        await service.restart_tree(attacker.id, confirmed=True)

        # The attacker's own latch is lifted; the victim's is untouched.
        service.require_tree_running(attacker.id)
        with pytest.raises(EmergencyStopActiveError):
            service.require_tree_running(victim_root.id)
        with pytest.raises(EmergencyStopActiveError):
            service.require_tree_running(victim_child.id)


@pytest.mark.asyncio
async def test_stale_restart_cannot_lift_a_newer_stops_latch(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A restart that lost the race must not clear the next generation.

    Provenance alone is a reusable authority id, so a restart holding a
    resolved-but-stale view would still match a latch the same authority
    wrote later: read generation 1, another restart clears it, a new stop
    latches generation 2, and the stale clear lands on generation 2 —
    silently resuming a tree that is currently stopped. Every stop mints
    a unique claim and every clear is a compare-and-set against the exact
    value read, so the stale attempt finds nothing to clear.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)
    generation_one = {
        session_id: row.labels[EMERGENCY_STOP_LABEL]
        for session_id in (root.id, child.id)
        if (row := conversation_store.get_conversation(session_id)) is not None
    }
    # Generation 1 is restarted, then the tree is stopped afresh.
    await service.restart_tree(root.id, confirmed=True)
    await service.stop_tree(root.id)
    generation_two = conversation_store.get_conversation(root.id)
    assert generation_two is not None
    assert generation_two.labels[EMERGENCY_STOP_LABEL] not in generation_one.values()
    stale = EmergencyStopService(
        cast(Any, _StoreServingStaleLatch(conversation_store, generation_one)),
        stop_session=lambda _session_id: None,
    )

    with pytest.raises(EmergencyStopConfirmationError):
        await stale.restart_tree(child.id, confirmed=True)

    # Generation 2 is intact: the tree is still stopped.
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(root.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(child.id)


@pytest.mark.asyncio
async def test_subtree_deeper_than_the_walk_is_not_reported_as_stopped(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A truncated subtree walk must not read as a completed stop.

    The descent is bounded, so a tree deeper than the bound leaves
    descendants neither stopped nor stamped. Marking the authority
    ``stopped`` anyway reported a clean stop over sessions whose runners
    were never touched. Truncation is surfaced and the tree is left
    ``retry`` so the stop can be re-run.
    """
    monkeypatch.setattr(emergency_stop_module, "_MAX_TREE_DEPTH", 1)
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    grandchild = conversation_store.create_conversation(
        parent_conversation_id=child.id, title="nested"
    )
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    result = await service.stop_tree(root.id)

    assert result.incomplete is True
    assert grandchild.id not in stopped
    persisted_root = conversation_store.get_conversation(root.id)
    assert persisted_root is not None
    assert persisted_root.labels[EMERGENCY_STOP_LABEL].startswith(_RETRY_VALUE)
    # Everything below the cut is still refused, through the ancestor.
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(grandchild.id)
    # And a restart refuses to lift an incomplete stop: the way out of
    # `retry` is to re-run the stop, not to clear it.
    with pytest.raises(EmergencyStopConfirmationError):
        await service.restart_tree(root.id, confirmed=True)


@pytest.mark.asyncio
async def test_unstamped_parent_cycle_is_not_reported_as_running(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """A cycle is unverifiable even before anything is stamped.

    Cycle detection used to end the walk as "fully resolved, no latch
    found", which is a fail-open: the rows past the cycle are exactly
    the ones that cannot be checked, and a stop above it would never be
    seen. A cycle must always mean "cannot verify".
    """
    first = conversation_store.create_conversation(title="first")
    second = conversation_store.create_conversation(
        parent_conversation_id=first.id, title="second"
    )
    _set_lineage(db_uri, first.id, parent_id=second.id, root_id=first.id)
    assert conversation_store.get_conversation(first.id) is not None
    # Nothing anywhere is latched.
    for session_id in (first.id, second.id):
        row = conversation_store.get_conversation(session_id)
        assert row is not None and EMERGENCY_STOP_LABEL not in row.labels

    with pytest.raises(EmergencyStopActiveError) as error:
        require_tree_running(conversation_store, second.id)

    assert "cannot be fully resolved" in str(error.value)


@pytest.mark.asyncio
async def test_chain_exactly_at_the_hop_limit_is_fully_resolved(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain whose last hop lands on a real root is not truncated.

    The bound counts hops, so spending the last one on a genuine root
    still resolves the lineage completely. Reporting that as truncated
    would fail closed on a perfectly healthy tree — every message and
    attach refused, with no latch anywhere.
    """
    monkeypatch.setattr(emergency_stop_module, "_MAX_LINEAGE_HOPS", 2)
    root = conversation_store.create_conversation()
    middle = conversation_store.create_conversation(parent_conversation_id=root.id, title="mid")
    leaf = conversation_store.create_conversation(parent_conversation_id=middle.id, title="leaf")

    # Exactly two hops (middle, then root) reach the real root.
    require_tree_running(conversation_store, leaf.id)

    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(leaf.id)
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(leaf.id)
    await service.restart_tree(leaf.id, confirmed=True)
    service.require_tree_running(leaf.id)


# ── Generation discipline on the sweep, on `retry`, and upward ───


def service_of(store: SqlAlchemyConversationStore) -> EmergencyStopService:
    """Return a service whose runner stop always succeeds."""
    return EmergencyStopService(store, stop_session=lambda _session_id: None)


def _latch_label(store: SqlAlchemyConversationStore, session_id: str) -> str | None:
    """Return one session's persisted latch value."""
    row = store.get_conversation(session_id)
    assert row is not None
    return row.labels.get(EMERGENCY_STOP_LABEL)


@pytest.mark.asyncio
async def test_stale_restart_cannot_clear_newer_members_outside_its_lineage(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The sweep must pin the generation on members too, not just lineage.

    Lineage rows are snapshotted at confirmation, but subtree members are
    read *during* the sweep — so a newer stop can have re-stamped them in
    between. Selecting those on authority alone let a stale restart clear
    part of the newer generation, fail its compare-and-set on the stale
    lineage rows, and still report success: a tree left half-latched and
    reported as resumed.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    sibling = conversation_store.create_conversation(
        parent_conversation_id=root.id, title="sibling"
    )
    service = EmergencyStopService(conversation_store, stop_session=lambda _session_id: None)
    await service.stop_tree(root.id)
    generation_one = {
        session_id: value
        for session_id in (root.id, child.id)
        if (value := _latch_label(conversation_store, session_id)) is not None
    }
    # Generation 1 is restarted; a new stop then latches generation 2.
    await service.restart_tree(root.id, confirmed=True)
    await service.stop_tree(root.id)
    sibling_generation_two = _latch_label(conversation_store, sibling.id)
    assert sibling_generation_two is not None
    assert sibling_generation_two not in generation_one.values()
    # The stale restart sees generation 1 on its own lineage (child, root)
    # while `sibling` — reached only by the sweep — reads live at
    # generation 2.
    stale = EmergencyStopService(
        cast(Any, _StoreServingStaleLatch(conversation_store, generation_one)),
        stop_session=lambda _session_id: None,
    )

    with pytest.raises(EmergencyStopConfirmationError):
        await stale.restart_tree(child.id, confirmed=True)

    # Nothing of generation 2 was cleared, and the tree is still stopped.
    assert _latch_label(conversation_store, sibling.id) == sibling_generation_two
    for session_id in (root.id, child.id, sibling.id):
        with pytest.raises(EmergencyStopActiveError):
            service.require_tree_running(session_id)


@pytest.mark.asyncio
async def test_incomplete_stop_is_re_run_not_restarted(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A `retry` latch is not something a restart may clear.

    ``retry`` records a stop that never finished — a runner refused, a
    member's latch could not be written, or the walk never reached every
    session. Clearing it resumes a tree that was never durably stopped
    everywhere, including sessions whose runners are still live. The stop
    has to be re-run to completion first.
    """
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    refuse = {child.id}

    def stop_unless_refused(session_id: str) -> None:
        """Fail the first stop of `child`, succeed everywhere after."""
        if session_id in refuse:
            raise RuntimeError("runner unavailable")

    service = EmergencyStopService(conversation_store, stop_session=stop_unless_refused)
    first = await service.stop_tree(root.id)
    assert first.incomplete is True
    incomplete_latch = _latch_label(conversation_store, root.id)
    assert incomplete_latch is not None and incomplete_latch.startswith(_RETRY_VALUE)

    with pytest.raises(EmergencyStopConfirmationError) as error:
        await service.restart_tree(root.id, confirmed=True)

    assert "re-run the emergency stop" in str(error.value)
    # Refused, not partially applied: the latch is exactly as it was.
    assert _latch_label(conversation_store, root.id) == incomplete_latch
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(child.id)

    # Re-running the stop to completion is what makes it restartable.
    refuse.clear()
    second = await service.stop_tree(root.id)
    assert second.incomplete is False
    restart = await service.restart_tree(root.id, confirmed=True)

    assert restart.root_conversation_id == root.id
    service.require_tree_running(root.id)
    service.require_tree_running(child.id)


@pytest.mark.asyncio
async def test_stop_reports_incomplete_when_it_cannot_reach_the_real_root(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that never reached the tree root must not report success.

    When the ancestor walk spends its hop bound, the stop latches the
    topmost row it could reach — not the tree's own root — so sessions
    elsewhere under the real root are outside the stopped region.
    ``incomplete`` only tracked runner failures, unwritable latches, and
    *downward* truncation, so this reported a clean, complete stop.
    """
    monkeypatch.setattr(emergency_stop_module, "_MAX_LINEAGE_HOPS", 1)
    root = conversation_store.create_conversation()
    middle = conversation_store.create_conversation(parent_conversation_id=root.id, title="mid")
    leaf = conversation_store.create_conversation(parent_conversation_id=middle.id, title="leaf")

    result = await service_of(conversation_store).stop_tree(leaf.id)

    # One hop reaches `middle`, so that is as high as the latch goes.
    assert result.root_conversation_id == middle.id
    assert result.incomplete is True
    middle_latch = _latch_label(conversation_store, middle.id)
    assert middle_latch is not None and middle_latch.startswith(_RETRY_VALUE)
    # The real root was never reached, and so was never latched.
    assert _latch_label(conversation_store, root.id) is None


# ---------------------------------------------------------------------------
# Dogfood review 2026-09-03, P1-4: a child's emergency-stop must not take the
# editor and the coordinator down with it.
# ---------------------------------------------------------------------------


def _family(conversation_store: SqlAlchemyConversationStore):
    root = conversation_store.create_conversation()
    editor = conversation_store.create_conversation(parent_conversation_id=root.id, title="editor")
    qa = conversation_store.create_conversation(parent_conversation_id=root.id, title="qa")
    qa_helper = conversation_store.create_conversation(
        parent_conversation_id=qa.id, title="qa-helper"
    )
    return root, editor, qa, qa_helper


@pytest.mark.asyncio
async def test_default_scope_stops_only_the_targets_subtree(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root, editor, qa, qa_helper = _family(conversation_store)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    result = await service.stop(qa.id)

    assert result.scope == "subtree"
    assert result.target_conversation_id == qa.id
    assert result.root_conversation_id == qa.id  # the latch sits on the target, not the root
    assert set(result.stopped_conversation_ids) == {qa.id, qa_helper.id}
    assert set(result.planned_conversation_ids) == {qa.id, qa_helper.id}
    assert stopped.index(qa_helper.id) < stopped.index(qa.id)
    assert editor.id not in stopped and root.id not in stopped
    for untouched in (root.id, editor.id):
        row = conversation_store.get_conversation(untouched)
        assert row is not None and not service.is_stopped(row)
    # The stopped child refuses work; its siblings and parent still run.
    with pytest.raises(EmergencyStopActiveError):
        service.require_tree_running(qa_helper.id)
    service.require_tree_running(editor.id)
    service.require_tree_running(root.id)


@pytest.mark.asyncio
async def test_session_scope_stops_the_target_alone(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    _root, _editor, qa, qa_helper = _family(conversation_store)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    result = await service.stop(qa.id, scope="session")

    assert result.scope == "session"
    assert stopped == [qa.id]
    assert result.planned_conversation_ids == (qa.id,)
    # A descendant of a latched row is refused through its ancestor's latch,
    # which is the documented fail-closed direction; the runner stop itself
    # was not sent to it.
    assert qa_helper.id not in stopped


@pytest.mark.asyncio
async def test_root_tree_scope_from_a_child_requires_confirmation(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root, editor, qa, qa_helper = _family(conversation_store)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    with pytest.raises(EmergencyStopConfirmationError) as excinfo:
        await service.stop(qa.id, scope="root-tree")
    assert root.id in str(excinfo.value) and "4 session(s)" in str(excinfo.value)
    assert stopped == []

    result = await service.stop(qa.id, scope="root-tree", confirmed=True)
    assert result.root_conversation_id == root.id
    assert set(result.stopped_conversation_ids) == {root.id, editor.id, qa.id, qa_helper.id}


@pytest.mark.asyncio
async def test_dry_run_reports_the_blast_radius_without_stopping(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root, editor, qa, qa_helper = _family(conversation_store)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)

    preview = await service.stop(qa.id, dry_run=True)
    assert preview.dry_run is True and stopped == []
    assert set(preview.planned_conversation_ids) == {qa.id, qa_helper.id}
    whole = await service.stop(qa.id, scope="root-tree", confirmed=True, dry_run=True)
    assert set(whole.planned_conversation_ids) == {root.id, editor.id, qa.id, qa_helper.id}
    for row_id in (root.id, editor.id, qa.id, qa_helper.id):
        row = conversation_store.get_conversation(row_id)
        assert row is not None and not service.is_stopped(row)


@pytest.mark.asyncio
async def test_turn_scope_interrupts_without_latching(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    _root, _editor, qa, _qa_helper = _family(conversation_store)
    stopped: list[str] = []
    interrupted: list[str] = []
    service = EmergencyStopService(
        conversation_store, stop_session=stopped.append, interrupt_turn=interrupted.append
    )

    result = await service.stop(qa.id, scope="turn")

    assert result.scope == "turn" and interrupted == [qa.id] and stopped == []
    row = conversation_store.get_conversation(qa.id)
    assert row is not None and not service.is_stopped(row)
    service.require_tree_running(qa.id)


@pytest.mark.asyncio
async def test_stop_tree_keeps_the_unconfirmed_whole_tree_contract(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The signal handler's entry point still stops everything from a child."""
    root, editor, qa, qa_helper = _family(conversation_store)
    stopped: list[str] = []
    service = EmergencyStopService(conversation_store, stop_session=stopped.append)
    result = await service.stop_tree(qa.id)
    assert result.scope == "root-tree"
    assert set(result.stopped_conversation_ids) == {root.id, editor.id, qa.id, qa_helper.id}
