# Jarvis command outcomes implementation plan

**Goal:** Keep management command replies compact and prevent HTTP success from
being mistaken for project delivery or execution.

**Architecture:** Shape mutation replies at the existing runner transport consumer.
Preserve the server's outcome, expose an explicit success flag, and keep status
and read_project as read-only ways to inspect evidence. No authority or dispatch
changes and no replay after ambiguous delivery.

**Tech stack:** Python, httpx, pytest.

**Scope:** runner/jarvis.py, tools/builtins/jarvis.py and runner tests; separate
server/jarvis_usage.py projection wired to server/jarvis_runtime.py with focused
server tests. Source-only committed handoff; no overlap with admission or Chess owners.

- [x] Baseline focused tests.
- [x] RED: large send reply; delivered/offline/deferred/uncertain; malformed
  successful HTTP reply; errors and read compatibility.
- [x] Implement compact mutation outcomes and document their meaning.
- [x] RED/GREEN: lossless bounded read pages, digest continuity, stable field
  selection, invalid cursor refusal before dispatch, separate observation clock.
- [x] RED/GREEN: recorded project cost and explicit priced/unpriced coverage,
  including descendants, excluding ancestors/siblings and the separate manager.
- [x] GREEN, focused static checks and exact diff self-review.
- [ ] Committed source handoff.

Small read responses remain unchanged. Large reads expose JSON text fragments,
SHA-256 and next_payload through the same authorized read tool. A changed digest
refuses continuation; response_path selects stable fields in a changing project.
Each page still reauthorizes against the server; no local cache bypasses revocation.
The observation server_time stays outside the content digest and is retained in
the page envelope. No evidence is silently dropped or persisted to a project file.
The delivered outcome means server input acceptance, not completed worker execution.

Cost coverage reuses the verified session tree and existing subtree identity helper.
It describes recorded telemetry, never a final invoice or full-project spend when
prices are missing. A paginated tree read is explicitly marked non-atomic.
