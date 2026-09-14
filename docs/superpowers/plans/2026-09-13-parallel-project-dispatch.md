# Parallel project dispatch

User authorized source integration and improved council/Jarvis/worker throughput.
The current HTTP reserve and bind paths reject independent launches sharing a
project revision. A bind conflict can strand an already created idle child.

Implement compatible dispatch revisions at the existing server/store boundary:
track each member's dispatch changes, keep phase/roster and actor-binding barriers,
and retry only SQLite CAS failures after reapplying the real governance transition.
Recheck project/account ceilings, ownership and scope against every fresh state.
Never retry a harness launch or infer execution from a reservation.
Preserve authenticated child validation and the server-observed output boundary.
The same CAS conflict also retained finished slots: simultaneous release/abandon
accepted only one completion. Apply the same compatibility to these transitions
after existing terminal/output proof; never retry that proof across target changes.

RED/GREEN: real HTTP plus SQLite simultaneous independent reserves and binds;
duplicate target, consumed budget, stale roster/phase/actor and missing route/child
remain rejected. Test contention and persisted bindings. Update the existing tool
contract to launch the independent wave before waiting, then refill available
capacity as results arrive. Global admission and runner dispatch remain owned by
the separate admission lane. This slice removes a concrete serialization barrier;
it does not claim a deterministic DAG scheduler or installed 60-worker throughput.
