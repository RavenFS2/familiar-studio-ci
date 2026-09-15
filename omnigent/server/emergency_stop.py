"""Durable emergency-stop control for a conversation tree."""

from __future__ import annotations

import inspect
import signal
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from typing import cast

from omnigent.entities import Conversation
from omnigent.server.emergency_stop_receipts import (
    CleanupReceipt,
    StopAttempt,
    current_stop_attempt,
)
from omnigent.stores.conversation_store import ConversationStore

EMERGENCY_STOP_LABEL = "omnigent.emergency_stop"

# Latch label grammar. Every completed latch carries the row that owned
# the stop plus that stop's unique claim id:
#
#   stopping:<claim>              in-flight stop, on the authority row
#   stopped:<authority_id>:<claim>   latched by that stop
#   retry:<authority_id>:<claim>     that stop did not finish; re-runnable
#   stopped / retry                  legacy or operator-written, self-owned
#
# The claim is minted per :meth:`EmergencyStopService.stop_tree` call, so
# it identifies one *generation* of a stop. Restart clears a latch only
# by compare-and-set against the exact value it read, which is what stops
# a stale restart from lifting a later generation's latch (ABA).
# The bare values double as the parsed latch *kinds*.
_STOPPED_VALUE = "stopped"
_RETRY_VALUE = "retry"
_STOPPING_VALUE = "stopping"
_STOPPING_PREFIX = f"{_STOPPING_VALUE}:"

# Bounds on the lineage walk and the subtree walk. Both sit far above any
# real spawn tree (a handful of levels deep); they exist so a corrupt
# parent cycle or a pathologically deep chain cannot turn one call into an
# unbounded store walk. Hitting either bound — or a cycle — means "cannot
# verify", never "running" and never "safe to unlatch".
_MAX_LINEAGE_HOPS = 512
_MAX_TREE_DEPTH = 512


class EmergencyStopError(RuntimeError):
    """Base error for emergency-stop lifecycle operations."""


class EmergencyStopActiveError(EmergencyStopError):
    """Raised when work is attached to a stopped conversation tree."""


class EmergencyStopConfirmationError(EmergencyStopError):
    """Raised when a restart is attempted without explicit confirmation."""


class EmergencyStopConversationNotFoundError(EmergencyStopError):
    """Raised when an emergency-stop target does not exist."""


#: What an emergency stop covers. ``turn`` interrupts the target's current turn
#: and latches nothing; ``session`` stops and latches the target alone;
#: ``subtree`` (the default) stops the target and every descendant; ``root-tree``
#: climbs to the real root first and needs ``confirmed=True`` when the target is
#: not that root, because stopping a QA child must never take the editor and the
#: coordinator down with it.
EMERGENCY_STOP_SCOPES: tuple[str, ...] = ("turn", "session", "subtree", "root-tree")
DEFAULT_EMERGENCY_STOP_SCOPE = "subtree"


@dataclass(frozen=True)
class EmergencyStopResult:
    """Result of stopping a conversation tree, subtree, session or turn."""

    root_conversation_id: str
    stopped_conversation_ids: tuple[str, ...]
    failed_conversation_ids: tuple[str, ...] = ()
    #: The scope that was applied (see :data:`EMERGENCY_STOP_SCOPES`).
    scope: str = "root-tree"
    #: The session the caller named.
    target_conversation_id: str | None = None
    #: Every session the scope covers — the blast radius the caller was told
    #: about, whether or not the stop ran (``dry_run``) or reached them all.
    planned_conversation_ids: tuple[str, ...] = ()
    #: ``True`` when nothing was stopped or latched: a preview only.
    dry_run: bool = False
    #: ``True`` when the stop could not prove it covered the whole tree:
    #: a runner refused, a member's latch could not be written, the
    #: subtree ran deeper than :data:`_MAX_TREE_DEPTH`, or the ancestor
    #: walk hit :data:`_MAX_LINEAGE_HOPS` without resolving the real root
    #: (so the latch sits on the topmost row it could reach, not the
    #: tree's own root). The tree is left ``retry``, which a restart
    #: refuses to clear — re-run the stop instead. Sessions outside the
    #: covered region are still refused through their latched ancestor.
    incomplete: bool = False


@dataclass(frozen=True)
class EmergencyRestartResult:
    """Result of authorizing a stopped tree to accept work again."""

    root_conversation_id: str


@dataclass(frozen=True)
class _Latch:
    """One parsed latch label value."""

    value: str
    kind: str
    authority_id: str | None
    claim: str | None


StopSession = Callable[[str], Awaitable[None] | None]


def install_emergency_stop_signal_handler(
    stop_current_tree: Callable[[], None],
) -> signal.Signals | None:
    """Bind ``SIGUSR2`` to the same current-tree stop callback when supported."""
    emergency_signal = getattr(signal, "SIGUSR2", None)
    if emergency_signal is None:
        return None
    signal.signal(emergency_signal, lambda _signum, _frame: stop_current_tree())
    return emergency_signal


def _latch_state(conversation: Conversation) -> str | None:
    """Return *conversation*'s own latch value, or ``None`` when unlatched."""
    state = conversation.labels.get(EMERGENCY_STOP_LABEL)
    return state if state is None else str(state)


def _parse_latch(conversation: Conversation) -> _Latch | None:
    """
    Parse *conversation*'s latch label, or ``None`` when unlatched.

    An unrecognized value is read as a plain stop with no provenance:
    the latch is honoured (fail closed) but claims nothing about who
    owns it.

    :param conversation: Row whose label is parsed.
    :returns: The parsed latch, or ``None`` when the row is unlatched.
    """
    value = _latch_state(conversation)
    if value is None:
        return None
    head, _, rest = value.partition(":")
    if head == _STOPPING_VALUE:
        return _Latch(value, _STOPPING_VALUE, None, rest or None)
    if head in (_STOPPED_VALUE, _RETRY_VALUE):
        authority_id, _, claim = rest.partition(":")
        return _Latch(value, head, authority_id or None, claim or None)
    return _Latch(value, _STOPPED_VALUE, None, None)


def _parent_pointer(conversation: Conversation) -> str | None:
    """Return the next id up the lineage, or ``None`` at a tree root."""
    if conversation.parent_conversation_id:
        return conversation.parent_conversation_id
    root_id = conversation.root_conversation_id
    return root_id if root_id and root_id != conversation.id else None


def _lineage(
    store: ConversationStore, conversation: Conversation
) -> tuple[list[Conversation], bool]:
    """
    Walk *conversation* and every resolvable ancestor, nearest first.

    Follows ``parent_conversation_id``, falling back to
    ``root_conversation_id`` when a row records no direct parent. A latch
    anywhere along this chain covers *conversation*, so callers must
    consider every level rather than the root hop alone: when a stop had
    to latch an intermediate node (its own root row being absent), that
    node is the only row carrying the authority latch.

    The second element reports whether the walk ended *without* proving
    it reached a root — the hop bound was hit with the chain still going,
    or a parent cycle blocked the way. Neither says anything about the
    ancestors it never read, so callers must not read "no latch found"
    off a truncated walk.

    An ancestor the store cannot resolve is **not** truncation: a row
    that does not exist carries no latch and can never be given one, and
    every member of a stopped tree carries its own stamped latch, so the
    walk has all it needs. Treating it as unverifiable would instead
    brick every sub-agent whose parent row was never persisted.

    :param store: Store used to resolve ancestors.
    :param conversation: Tree member to walk up from.
    :returns: ``(rows, truncated)`` — *conversation* plus its resolvable
        ancestors nearest-first, and whether the walk is inconclusive.
    """
    rows = [conversation]
    seen = {conversation.id}
    current = conversation
    for _ in range(_MAX_LINEAGE_HOPS):
        next_id = _parent_pointer(current)
        if next_id is None:
            return rows, False
        if next_id in seen:
            # A parent cycle. Whether or not anything is stamped yet, the
            # rows beyond the cycle are unreachable from here, so this
            # walk can never conclude the tree is running.
            return rows, True
        ancestor = store.get_conversation(next_id)
        if ancestor is None:
            return rows, False
        seen.add(next_id)
        rows.append(ancestor)
        current = ancestor
    # The hop bound is spent. That is only truncation if the chain
    # actually continues: a chain of exactly _MAX_LINEAGE_HOPS ending at
    # a genuine root is fully resolved.
    return rows, _parent_pointer(current) is not None


def require_tree_running(store: ConversationStore, conversation_id: str) -> None:
    """Fail closed when *conversation_id* belongs to a stopped tree."""
    conversation = store.get_conversation(conversation_id)
    if conversation is None:
        raise EmergencyStopConversationNotFoundError(conversation_id)
    rows, truncated = _lineage(store, conversation)
    for row in rows:
        latch = _parse_latch(row)
        if latch is None:
            continue
        if latch.kind == _STOPPED_VALUE:
            raise EmergencyStopActiveError(
                f"conversation tree {row.id!r} is emergency-stopped; "
                "an explicitly confirmed restart is required"
            )
        raise EmergencyStopActiveError(f"conversation tree {row.id!r} is stopping")
    if truncated:
        # The walk never reached a root, so an ancestor it could not read
        # may hold a latch. Concluding "running" here would be a
        # fail-OPEN on exactly the corrupt lineage most likely to need
        # stopping.
        raise EmergencyStopActiveError(
            f"conversation lineage of {conversation_id!r} cannot be fully resolved "
            "(cycle or excessive depth); refusing to treat the tree as running"
        )


class EmergencyStopService:
    """Latch, stop, and restart one durable conversation tree."""

    def __init__(
        self,
        store: ConversationStore,
        *,
        stop_session: StopSession,
        interrupt_turn: StopSession | None = None,
    ) -> None:
        self._store = store
        self._stop_session = stop_session
        receipt_factory = getattr(store, "emergency_stop_receipts", None)
        self._cleanup_receipts: MutableMapping[str, CleanupReceipt] = (
            cast(MutableMapping[str, CleanupReceipt], receipt_factory())
            if callable(receipt_factory)
            else {}
        )
        # ``turn`` scope: interrupt the current turn without killing the
        # session or latching anything. ``None`` disables that scope.
        self._interrupt_turn = interrupt_turn

    def _conversation(self, conversation_id: str) -> Conversation:
        conversation = self._store.get_conversation(conversation_id)
        if conversation is None:
            raise EmergencyStopConversationNotFoundError(conversation_id)
        return conversation

    def _lineage(self, conversation_id: str) -> tuple[list[Conversation], bool]:
        """Resolve the target's lineage, nearest first."""
        return _lineage(self._store, self._conversation(conversation_id))

    @staticmethod
    def _authority_row(rows: list[Conversation]) -> Conversation:
        """
        Pick the row a latch over *rows* is claimed on.

        The topmost ancestor already carrying a latch wins, so a stop or
        restart aimed at a member of a latched tree resolves to the row
        that owns it. Otherwise the topmost *resolvable* ancestor wins:
        normally the tree root, and the target itself when its lineage
        dangles (a sub-agent whose parent row was never persisted, or a
        parent not visible to this store). A row that does not exist can
        carry no latch and can never be given one, so latching the
        reachable subtree keeps the session both usable and stoppable
        instead of failing closed forever with no restart able to clear
        it.
        """
        latched = [row for row in rows if _latch_state(row) is not None]
        return latched[-1] if latched else rows[-1]

    @staticmethod
    def _owning_authority_id(row: Conversation, lineage_ids: set[str]) -> str:
        """
        Return the authority a restart may honour for *row*'s latch.

        A latch value is a label, and labels are attacker-adjacent data:
        a session owner who can write this key could otherwise name
        *someone else's* session as their latch's authority and have a
        restart on their own session sweep that victim's tree — no access
        check on the victim anywhere in the path. So a recorded authority
        is honoured only when it is genuinely an ancestor-or-self of the
        target being restarted (``lineage_ids``); anything else is read
        as self-owned, which confines the sweep to the claimant's own
        subtree.

        :param row: Latched row whose provenance is being resolved.
        :param lineage_ids: Ids on the restart target's resolved lineage.
        :returns: The authority id to sweep for this latch.
        """
        latch = _parse_latch(row)
        recorded = latch.authority_id if latch is not None else None
        if recorded is not None and recorded in lineage_ids:
            return recorded
        return row.id

    def _latch_member(self, session_id: str, *, authority_id: str, claim: str) -> bool:
        """
        Stamp the durable latch on one stopped tree member.

        The latch has to persist on the member's own row rather than be
        re-derived from the authority's row on every guard call. A member
        whose latched ancestor is momentarily unreadable — replica lag, a
        workspace-visibility change, a half-restored dump — would
        otherwise read as running and accept work the operator stopped,
        and a descendant of a fallback latch would never see it at all.

        The stamp records this stop's authority and claim so a later
        restart lifts exactly the latches that stop created. One stop
        owns one generation across its whole region, so a member left
        over from a superseded attempt by the *same* authority is
        re-stamped; a member latched by any *other* stop is left alone.

        :param session_id: Tree member that was just stopped.
        :param authority_id: Row holding this stop's claim; it already
            carries the claim label and must keep it.
        :param claim: This stop's unique claim id.
        :returns: Whether the member is latched afterwards.
        """
        if session_id == authority_id:
            return True
        derived = f"{_STOPPED_VALUE}:{authority_id}:{claim}"
        member = self._store.get_conversation(session_id)
        latch = None if member is None else _parse_latch(member)
        if latch is None:
            return self._store.compare_and_set_label(
                session_id, EMERGENCY_STOP_LABEL, {None}, derived
            )
        if latch.value == derived:
            return True
        if latch.authority_id == authority_id and latch.kind in (_STOPPED_VALUE, _RETRY_VALUE):
            # A superseded generation of this same tree's stop — from a
            # first attempt that ended in ``retry`` and is being re-run.
            # Adopt it into the current generation, or one restart could
            # not lift the whole region: the authority row would carry
            # the new claim while these members kept the old one, and a
            # generation-exact sweep would leave them latched with no
            # call able to reach them. Compare-and-set against the exact
            # value read, so a concurrent newer stamp is not overwritten.
            return self._store.compare_and_set_label(
                session_id, EMERGENCY_STOP_LABEL, {latch.value}, derived
            )
        # Another stop owns this row, or one is in flight: it is
        # fail-closed either way, and overwriting would erase that stop's
        # provenance (or steal its claim).
        return True

    def is_stopped(self, conversation: Conversation) -> bool:
        """Return whether *conversation* is the latched root snapshot."""
        return conversation.labels.get(EMERGENCY_STOP_LABEL) is not None

    def require_tree_running(self, conversation_id: str) -> None:
        """Fail closed when the target's root carries the stop latch."""
        require_tree_running(self._store, conversation_id)

    def _tree_levels(self, root_id: str) -> tuple[list[list[str]], bool]:
        """
        Enumerate the subtree under *root_id*, one generation per level.

        Carries the same cycle and depth protection as :func:`_lineage`:
        a corrupted ``parent_conversation_id`` cycle (``a -> b -> a``)
        would otherwise walk forever, hanging every stop and restart that
        touches the affected tree.

        :param root_id: Row to descend from.
        :returns: ``(levels, truncated)`` — generations nearest-first,
            and whether the depth bound cut the walk with descendants
            still unvisited.
        """
        levels = [[root_id]]
        seen = {root_id}
        while True:
            children_by_parent = self._store.list_child_conversation_ids_by_parent(levels[-1])
            children: list[str] = []
            for parent in levels[-1]:
                for child in children_by_parent[parent]:
                    if child in seen:
                        continue
                    seen.add(child)
                    children.append(child)
            if not children:
                return levels, False
            if len(levels) >= _MAX_TREE_DEPTH:
                # Descendants exist below the bound and will not be
                # stopped or stamped by this walk. Callers must not
                # report full coverage.
                return levels, True
            levels.append(children)

    async def stop_tree(self, conversation_id: str) -> EmergencyStopResult:
        """Latch and stop every session in the target's tree, leaf-first.

        The pre-scope contract: the whole tree from the real root, no
        confirmation asked. Kept for the signal handler and older callers;
        the endpoint goes through :meth:`stop` with an explicit scope.
        """
        return await self.stop(conversation_id, scope="root-tree", confirmed=True)

    def _planned(
        self, scope: str, target: Conversation, authority: Conversation
    ) -> tuple[list[list[str]], bool]:
        """The generations *scope* covers, nearest-first, and whether the walk was cut."""
        if scope in ("turn", "session"):
            return [[target.id]], False
        return self._tree_levels(authority.id)

    async def stop(
        self,
        conversation_id: str,
        *,
        scope: str = DEFAULT_EMERGENCY_STOP_SCOPE,
        confirmed: bool = False,
        dry_run: bool = False,
    ) -> EmergencyStopResult:
        """
        Stop *conversation_id* at the requested *scope*.

        :param conversation_id: The session the caller named.
        :param scope: One of :data:`EMERGENCY_STOP_SCOPES`.
        :param confirmed: Required for ``root-tree`` when the target is not
            itself the root: the caller must have seen the blast radius.
        :param dry_run: Report the planned sessions without stopping or
            latching anything.
        :returns: What was (or would be) stopped.
        :raises ValueError: On an unknown scope.
        :raises EmergencyStopConfirmationError: When ``root-tree`` climbs
            above the target without ``confirmed``.
        :raises EmergencyStopActiveError: When the region is already
            stopping, or its ownership was lost mid-drain.
        """
        if scope not in EMERGENCY_STOP_SCOPES:
            raise ValueError(f"unknown emergency-stop scope {scope!r}")
        # A truncated lineage is no reason to refuse a stop: stopping is
        # the safe direction, and the rows that did resolve are enough to
        # claim an authority over the reachable tree. It does mean the
        # stop cannot claim to have reached the real root, so it feeds
        # ``incomplete`` below.
        rows, lineage_truncated = self._lineage(conversation_id)
        target = rows[0]
        root = self._authority_row(rows) if scope == "root-tree" else target
        if scope == "root-tree" and root.id != target.id and not confirmed:
            levels, _cut = self._tree_levels(root.id)
            planned = tuple(session_id for level in levels for session_id in level)
            raise EmergencyStopConfirmationError(
                f"emergency-stop scope root-tree from {target.id!r} would stop the whole "
                f"tree under {root.id!r} ({len(planned)} session(s): {', '.join(planned)}); "
                "pass confirmed=true, or use scope subtree/session/turn"
            )
        levels, level_truncated = self._planned(scope, target, root)
        planned = tuple(session_id for level in levels for session_id in level)
        if dry_run:
            return EmergencyStopResult(
                root.id,
                (),
                scope=scope,
                target_conversation_id=target.id,
                planned_conversation_ids=planned,
                dry_run=True,
                incomplete=level_truncated or lineage_truncated,
            )
        if scope == "turn":
            if self._interrupt_turn is None:
                raise EmergencyStopError("emergency-stop scope turn is not available here")
            result = self._interrupt_turn(target.id)
            if inspect.isawaitable(result):
                await result
            return EmergencyStopResult(
                root.id,
                (target.id,),
                scope=scope,
                target_conversation_id=target.id,
                planned_conversation_ids=planned,
            )
        return await self._drain(
            root,
            scope=scope,
            target=target,
            lineage_truncated=lineage_truncated,
        )

    async def _drain(
        self,
        root: Conversation,
        *,
        scope: str,
        target: Conversation,
        lineage_truncated: bool,
    ) -> EmergencyStopResult:
        """Latch *root* and stop every member of the scoped region, leaf-first."""
        current = _parse_latch(root)
        # Retry incomplete stops and re-check our own completed stop. Older
        # versions could latch success while a runner or its task stayed live.
        # Keep the latch throughout; another authority's latch is never stolen.
        expected: set[str | None] = {None}
        if current is not None and (
            current.kind == _RETRY_VALUE
            or (current.kind == _STOPPED_VALUE and current.authority_id == root.id)
        ):
            expected.add(current.value)
        claim = uuid.uuid4().hex
        if not self._store.compare_and_set_label(
            root.id, EMERGENCY_STOP_LABEL, expected, f"{_STOPPING_PREFIX}{claim}"
        ):
            refreshed = _parse_latch(self._conversation(root.id))
            if refreshed is not None and refreshed.kind == _STOPPED_VALUE:
                return EmergencyStopResult(root.id, ())
            raise EmergencyStopActiveError(f"conversation tree {root.id!r} is already stopping")

        attempt = StopAttempt(
            root.id,
            claim,
            current.claim if current is not None and current.authority_id == root.id else None,
            self._cleanup_receipts,
        )
        stopped: list[str] = []
        failed: list[str] = []
        unlatched: list[str] = []
        truncated_tree = False
        attempted: set[str] = set()
        while True:
            levels, level_truncated = self._planned(scope, target, root)
            truncated_tree = truncated_tree or level_truncated
            pending = [
                session_id
                for level in reversed(levels)
                for session_id in level
                if session_id not in attempted
            ]
            if not pending:
                break
            for session_id in pending:
                attempted.add(session_id)
                token = current_stop_attempt.set(attempt)
                try:
                    captured = self._conversation(session_id)
                    binding = (captured.runner_id, captured.host_id)
                    result = self._stop_session(session_id)
                    if inspect.isawaitable(result):
                        await result
                    refreshed = self._conversation(session_id)
                    if (refreshed.runner_id, refreshed.host_id) != binding:
                        raise EmergencyStopActiveError("runner binding changed during stop")
                    if attempt.confirmed(session_id, binding):
                        attempt.record_stopped(session_id, binding)
                except Exception:  # noqa: BLE001 - runner failures must not abort tree drain
                    failed.append(session_id)
                else:
                    stopped.append(session_id)
                finally:
                    current_stop_attempt.reset(token)
                # Latch even a member whose runner stop failed: the
                # subtree must refuse work regardless of how cleanly the
                # process went down. A latch write can itself fail (row
                # deleted mid-drain, store/transaction error), and that
                # must not abort the drain either — the remaining members
                # would silently keep their runners AND stay unlatched,
                # the exact fail-open this latch exists to close. Record
                # it and carry on.
                try:
                    if not self._latch_member(session_id, authority_id=root.id, claim=claim):
                        unlatched.append(session_id)
                except Exception:  # noqa: BLE001 - see above
                    unlatched.append(session_id)
        incomplete = bool(failed or unlatched or truncated_tree or lineage_truncated)
        final_state = (
            f"{_RETRY_VALUE}:{root.id}:{claim}"
            if incomplete
            else f"{_STOPPED_VALUE}:{root.id}:{claim}"
        )
        if not self._store.compare_and_set_label(
            root.id, EMERGENCY_STOP_LABEL, {f"{_STOPPING_PREFIX}{claim}"}, final_state
        ):
            raise EmergencyStopActiveError(
                f"conversation tree {root.id!r} stop ownership was lost"
            )
        return EmergencyStopResult(
            root.id,
            tuple(stopped),
            tuple(failed),
            incomplete=incomplete,
            scope=scope,
            target_conversation_id=target.id,
            planned_conversation_ids=tuple(attempted),
        )

    async def restart_tree(
        self, conversation_id: str, *, confirmed: bool
    ) -> EmergencyRestartResult:
        """Clear every latch covering the target, after explicit confirmation."""
        rows, truncated = self._lineage(conversation_id)
        latched = [row for row in rows if _latch_state(row) is not None]
        authority = self._authority_row(rows)
        if not confirmed:
            raise EmergencyStopConfirmationError("emergency-stop restart requires confirmed=true")
        if truncated:
            # Same rule as the guard: an ancestor this walk could not
            # reach may hold a latch, and lifting only what was read
            # would report a restart that did not actually free the tree.
            raise EmergencyStopActiveError(
                f"conversation lineage of {conversation_id!r} cannot be fully resolved "
                "(cycle or excessive depth); refusing to clear a latch it cannot verify"
            )
        kinds = {(_parse_latch(row) or _EMPTY_LATCH).kind for row in latched}
        if _STOPPING_VALUE in kinds:
            raise EmergencyStopConfirmationError(
                "emergency-stop restart is allowed only after tree stop completes"
            )
        if _RETRY_VALUE in kinds:
            # ``retry`` means that stop never finished: a runner refused,
            # a member's latch could not be written, or the walk did not
            # reach every session. Clearing it would resume a tree that
            # was never durably stopped everywhere — including sessions
            # whose runners are still live. The way out is to re-run the
            # stop until it completes, not to lift it.
            raise EmergencyStopConfirmationError(
                "emergency-stop restart is allowed only after tree stop completes; "
                "this tree's stop is incomplete — re-run the emergency stop first"
            )
        # One confirmed restart clears every latch that blocks the
        # target: the ancestors covering it (a fallback latch on an
        # intermediate node included) plus, for each of those stops, the
        # members it stamped. Clearing only the resolved authority would
        # leave a narrower latch standing with no call able to reach it.
        #
        # Two rules bound the sweep. Provenance: only members stamped by
        # a stop being lifted are touched, so an unrelated subtree
        # stopped on its own — and later reattached under this tree —
        # keeps its latch. Generation: a member joins the sweep only if
        # it carries one of the exact ``(authority, claim)`` pairs read
        # off the lineage above, and every clear is a compare-and-set
        # against the exact value read for that row.
        #
        # Both halves of the generation rule matter. The lineage rows are
        # snapshotted here, but subtree members are read *during* the
        # sweep, so a newer stop can have re-stamped them in between:
        # selecting those on authority alone would let a stale restart
        # clear part of the newer generation, fail on the (stale) lineage
        # rows, and still report success — a tree left half-latched and
        # reported as resumed.
        lineage_ids = {row.id for row in rows}
        scope: dict[str, str] = {}
        honored: set[tuple[str, str | None]] = set()
        for row in latched:
            value = _latch_state(row)
            if value is None:
                continue
            scope[row.id] = value
            authority_id = self._owning_authority_id(row, lineage_ids)
            latch = _parse_latch(row)
            # A claim is this stop's generation only when the row's
            # recorded authority is the one being honoured; a rejected
            # (forged) authority carries no usable generation.
            claim = (
                latch.claim if latch is not None and latch.authority_id == authority_id else None
            )
            honored.add((authority_id, claim))
        sweep_truncated = False
        for authority_id in {authority_id for authority_id, _claim in honored}:
            levels, level_truncated = self._tree_levels(authority_id)
            sweep_truncated = sweep_truncated or level_truncated
            for level in levels:
                for session_id in level:
                    if session_id in scope:
                        continue
                    member = self._store.get_conversation(session_id)
                    if member is None:
                        continue
                    member_latch = _parse_latch(member)
                    if member_latch is None:
                        continue
                    member_authority = member_latch.authority_id
                    if member_authority is None:
                        continue
                    if (member_authority, member_latch.claim) not in honored:
                        continue
                    scope[session_id] = member_latch.value
        if sweep_truncated:
            raise EmergencyStopActiveError(
                f"conversation subtree of {authority.id!r} exceeds {_MAX_TREE_DEPTH} levels; "
                "refusing to report a restart it cannot fully apply"
            )
        # Invalidate before lifting any latch; even a partially failed restart
        # must never reuse execution evidence after work could be admitted.
        invalidate = getattr(self._cleanup_receipts, "invalidate", None)
        if callable(invalidate):
            invalidate(honored)
        else:
            for session_id, receipt in list(self._cleanup_receipts.items()):
                if (receipt.authority_id, receipt.claim) in honored:
                    self._cleanup_receipts.pop(session_id, None)
        cleared = False
        for session_id, expected_value in scope.items():
            if self._store.compare_and_set_label(
                session_id, EMERGENCY_STOP_LABEL, {expected_value}, None
            ):
                cleared = True
        if not cleared:
            raise EmergencyStopConfirmationError(
                "emergency-stop restart is allowed only after tree stop completes"
            )
        return EmergencyRestartResult(authority.id)


_EMPTY_LATCH = _Latch("", _STOPPED_VALUE, None, None)
