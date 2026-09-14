# Durable Global Admission Design

Date: 2026-09-13
Status: approved for immediate implementation by the user
Delivery: source-only, then fast-forward merge into `fix/windows-personal-release`

## Problem

Familiar Studio currently enforces mutating workspace exclusivity for `sys_session_send` in `omnigent.runner.wave_gate`. Its reservation registry is process-local, so a runner restart forgets every active writer. `project_delegate` uses a separate project CAS reservation and does not enter the wave gate at all. Two projects, runners, hosts, or restarted processes can therefore admit overlapping writers.

The platform needs one server-owned admission fact that survives process restarts and is shared by both real dispatch paths.

## Goals

- Atomically admit or refuse a dispatch before child creation or message delivery.
- Enforce one writer for equal or nested canonical workspace scopes across all projects, runners, and hosts in the database workspace.
- Preserve read-only dispatches: a dispatch with no mutating scope never blocks or is blocked by workspace ownership.
- Enforce provider-account and host ceilings only when they are explicitly declared.
- Bind a pending reservation to the real child session, release it on failed launch or terminal work, and reconcile proven orphans after restart.
- Keep project governance responsible for organization and budget decisions while the admission store owns platform-wide resource ownership.

## Non-goals

- Provider billing, token quota forecasting, cooldown scheduling, or cost optimization.
- Invented concurrency defaults.
- Replacing project governance, durable Tasks, runner supervision, or emergency-stop policy.
- Rebuilding, installing, restarting, or modifying the live desktop runtime.

## Source of truth

SQLite/server storage is authoritative. The old runner-local wave module remains only as a pure compatibility/test adapter; both production consumers require the server API and fail closed without confirmed admission.

An admission reservation stores:

- reservation id and workspace tenant id;
- actor session, optional project, runner, and host identity derived by the server;
- seat id, agent name, provider family, and provider account;
- zero or one canonical mutating workspace scope;
- `pending`, `bound`, or `released` state;
- optional child session id;
- lease deadline, creation/update timestamps, and terminal release reason.

Active means `pending` or `bound` with an unexpired lease. Released rows remain as auditable history.

## Canonical scope

The runner sends the concrete child workspace only when `args.purpose == "implement"`. The server canonicalizes it before persistence:

- surrounding whitespace, empty paths, `.` and `..` segments are rejected;
- separators become `/`;
- Windows drive letters and path segments are case-folded;
- Unix paths retain case;
- the root/drive anchor is retained, so relative and absolute aliases cannot collide accidentally;
- overlap is segment-based: equal scopes and ancestor/descendant scopes conflict.

The server never accepts a pre-canonicalized ownership claim in place of the concrete workspace. Project delegates already resolve the accepted relative member scope beneath the durable project root; that concrete target is sent through the same canonicalizer.

## API and authority

Three authenticated internal endpoints are added under `/v1/admissions`:

- `POST /reservations` validates edit access to `actor_session_id`, derives project/runner/host facts from the stored conversation, reaps only expired leases, evaluates active rows atomically, and inserts one pending reservation.
- `POST /reservations/{id}/bind` validates the child is a direct child of the actor, matches the project/runner/host boundary, and atomically binds the reservation.
- `POST /reservations/{id}/release` allows the owner runner/session path to release its reservation id, or releases by verified child identity on terminal delivery. Repeated release is idempotent.

Refusals are HTTP 409 with stable reason codes and blocking seat ids from the existing pure `wave_admission` kernel. Malformed or unauthorized requests fail closed.

## Explicit ceilings

There are no defaults.

- Project delegation passes the already accepted `limits.max_per_account`; the endpoint checks that value against active rows for the server-derived project/provider account. A direct `sys_session_send` declares no provider-account ceiling unless a future trusted policy supplies one.
- A host may advertise `max_concurrent_admissions` in `host.hello`, sourced from `host.max_concurrent_admissions` in its config. The value must be a positive integer. `None` means no host ceiling. The server persists it in `HostStore` and applies it to admissions whose actor is bound to that host.

Provider identity comes from the resolved worker route/harness, never from model prose. The server stores the caller-supplied family/account only after the caller has selected an authorized route; project delegation cross-checks those values against its server-pinned member facts before dispatch.

## Lifecycle and recovery

1. Consumer acquires a pending reservation before creating a child or posting a new turn.
2. On a new child, the consumer creates the child, performs project binding if applicable, then binds the admission to that child before sending the first message.
3. On an existing child, it binds immediately before posting the message.
4. Any create/bind/message failure releases the admission before returning an error.
5. The runner keeps only a child-to-reservation correlation and schedules an idempotent server release when the child turn becomes completed, failed, or cancelled.
6. A fresh server process reads the same active rows. It releases rows only when the lease has expired or when durable child state proves terminal. Ambiguous rows remain blocking until the bounded deadline.
7. A reconnecting host reports its live runner ids. Reservations tied to a runner missing from that authoritative reconnect snapshot are released as `runner_lost`; reservations for live runner ids have their lease renewed.

Pending leases are short (two minutes); bound leases are six hours and are renewed by authoritative host reconnect/heartbeat evidence. These bounds prevent a crash from creating permanent deadlock without guessing that ambiguous work is safe to duplicate.

## Consumer integration

`sys_session_send` replaces production calls to the process-local reserve/commit/release functions with an async admission client helper. Its existing validation and local work registry remain unchanged.

`project_delegate` first obtains its existing governance reservation, then acquires the global admission using the accepted member workspace, provider family, account key, and `max_per_account`. Project bind still happens before the first message. Any failure attempts both idempotent releases and reports uncertainty rather than replaying.

## Failure semantics

- Scope/provider/host conflicts are actionable refusals and do not create children.
- A server/network failure before confirmed acquire fails closed.
- An unreadable acquire response is treated as uncertain: the caller reports the reservation id and does not replay automatically.
- Release failures are logged and left for lease/restart reconciliation; they do not turn a completed worker result into failure.
- No endpoint deletes reservation history.

## Verification

Focused tests must demonstrate:

- two concurrent store instances cannot both acquire overlapping scopes;
- equal and nested scopes refuse while siblings and read-only seats pass;
- an explicitly declared provider-account or host ceiling refuses the next seat, while missing ceilings do not;
- failed create/message paths release pending/bound reservations;
- bind validates real child ownership;
- terminal completion releases by child;
- restart sees the same reservation; expired leases and a proven missing runner reconcile, while ambiguous unexpired leases remain blocking;
- host hello/config encoding and persistence preserve `None` versus a positive ceiling;
- both `sys_session_send` and `project_delegate` call the durable API.

Fresh focused pytest, migration-head, OpenAPI drift, Ruff, scoped Pyrefly, changed-file hot-size, orphan-kernel, and exact-diff checks are required before merge.
