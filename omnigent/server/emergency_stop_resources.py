"""An emergency stop releases the seats and reservations it held.

What was missing
----------------

Stopping a session already killed its runner, drained its subtree
leaf-first, latched every member against new work, and abandoned the
session's running Tasks. It did not release anything the session was
*holding*. In the early WHOCPA run the runner went down while the
coordinator's admission seat, its project reservation and its queue node
all stayed active: the project could not admit a replacement worker
(the seat was taken), `queue_retire` refused ("active or uncertain queue
work must be reconciled"), and the governance record still named a
session that no longer existed. Each of those had to be unpicked by hand.

The rule
--------

Releasing is part of the stop, not a follow-up. This module is the one
place that frees what a stopped session held:

- admission reservations it holds as the *child* (its own seat) and as
  the *actor* (seats it claimed for children it will now never launch);
- project-governance reservations bound to it, marked
  ``emergency_stopped`` so the record says why the seat came back;
- the queue node bound to it, moved to ``uncertain`` — the honest state
  after a kill. The platform does not know how far the node got, so the
  node must be reconciled and must never be replayed blindly.

Delivery leases the admission store protects are left alone: they are
released by their own terminal evidence, not by a stop.

Failure propagates. The caller runs inside the stop barrier, where an
exception marks that member failed and the whole tree latches ``retry:``
instead of ``stopped:``. A stop that could not free a seat must not
report itself complete — that was the original defect, one layer up.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

_logger = logging.getLogger(__name__)

#: Recorded on every reservation this module frees, and on the queue node.
EMERGENCY_STOP_RELEASE_REASON = "emergency_stop"
#: Reason stamped on a queue node whose session was killed mid-flight.
UNCERTAIN_NODE_REASON = "emergency_stopped_do_not_replay"


@dataclass(frozen=True, slots=True)
class ReleasedResources:
    """What one stopped session was holding.

    :param admission_as_child: Seats the session occupied itself.
    :param admission_as_actor: Seats it had claimed for children.
    :param governance_reservations: Project reservations bound to it.
    :param uncertain_nodes: Queue nodes moved to ``uncertain``.
    """

    admission_as_child: int = 0
    admission_as_actor: int = 0
    governance_reservations: int = 0
    uncertain_nodes: int = 0

    @property
    def total(self) -> int:
        """:returns: How many holdings were released in all."""
        return (
            self.admission_as_child
            + self.admission_as_actor
            + self.governance_reservations
            + self.uncertain_nodes
        )


def _release_sync(storage_location: str, session_id: str) -> ReleasedResources:
    """Free everything *session_id* holds, in one thread.

    :param storage_location: The server's storage location.
    :param session_id: The session whose stop was confirmed.
    :returns: A count per kind of holding.
    """
    from omnigent.stores.admission_store import AdmissionStore
    from omnigent.stores.project_governance_store import ProjectGovernanceStore

    admission = AdmissionStore(storage_location)
    as_child = admission.release_by_child(session_id, reason=EMERGENCY_STOP_RELEASE_REASON)
    as_actor = admission.release_by_actor(session_id, reason=EMERGENCY_STOP_RELEASE_REASON)
    governance = ProjectGovernanceStore(storage_location).release_session_reservations(
        session_id,
        reason=EMERGENCY_STOP_RELEASE_REASON,
        node_reason=UNCERTAIN_NODE_REASON,
    )
    return ReleasedResources(
        admission_as_child=as_child,
        admission_as_actor=as_actor,
        governance_reservations=governance["reservations"],
        uncertain_nodes=governance["nodes"],
    )


async def release_stopped_session_resources(
    conversation_store: Any,
    session_id: str,
) -> ReleasedResources:
    """Release the seats and reservations a stopped session held.

    Called from the emergency-stop executor while it still holds the stop
    barrier for *session_id*, after the runner is confirmed down and the
    session's Tasks are reconciled — so nothing can re-acquire a seat
    between the kill and the release.

    :param conversation_store: The server's conversation store; only its
        ``storage_location`` is used, so no new dependency reaches the
        route that calls this.
    :param session_id: The stopped session.
    :returns: A count per kind of holding; all zeros when the session held
        nothing, which is the ordinary case for a solo chat.
    :raises Exception: Any store failure, so the stop records this member
        as failed and the tree latches ``retry:`` rather than ``stopped:``.
    """
    storage_location = getattr(conversation_store, "storage_location", None)
    if not isinstance(storage_location, str):
        # Non-SQL/custom deployments hold no admission or governance rows.
        return ReleasedResources()
    released = await asyncio.to_thread(_release_sync, storage_location, session_id)
    if released.total:
        _logger.info(
            "Emergency stop of %s released %d admission seat(s), %d project reservation(s) "
            "and marked %d queue node(s) uncertain",
            session_id,
            released.admission_as_child + released.admission_as_actor,
            released.governance_reservations,
            released.uncertain_nodes,
        )
    return released


__all__ = [
    "EMERGENCY_STOP_RELEASE_REASON",
    "UNCERTAIN_NODE_REASON",
    "ReleasedResources",
    "release_stopped_session_resources",
]
