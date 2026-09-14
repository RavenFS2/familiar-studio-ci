# Familiar Studio single-user desktop threat model

## Executive summary

The protected deployment is the Windows desktop described in the remediation plan:
one user, one loopback backend, remote harness hosts authenticated separately.
The largest risks are unauthorized execution through host identity, disclosure through
sharing, and substitution of the installed executable. Local account compromise is
outside the guarantees of loopback authentication. This document is a source review,
not a claim of a penetration test or signed release acceptance.

## Scope and assumptions

Scope: packaged backend launch, server authentication/sharing, runner authority,
Electron IPC, and release chain. The user-supplied plan establishes this deployment;
multi-tenant Internet hosting and protection against a Windows administrator are excluded.
Provider credentials, project files and conversations are sensitive. Remote hosts may
use POSIX paths even when the server uses Windows. Outstanding external dependency:
trusted signing certificate and isolated installation QA environment.

## System model

### Primary components

Electron starts `web/electron/src/packaged_backend.js`, which supplies a loopback
address and launch token file to the frozen backend. `omnigent/cli.py` configures
authentication before server startup. SQLite stores tasks and reservations. Runner
adapters execute tools against project workspaces; providers receive requested prompts.

### Data flows and trust boundaries

- Browser → server: HTTP session/settings requests; same-machine header fallback is
  intentional in local mode. Authenticated deployments use accounts/OIDC. Request
  schemas, permission checks and explicit sharing confirmation constrain writes.
- Electron → backend: local process launch and token file, restricted token ACL;
  health identity must match the launch. No token belongs in argv or URLs.
- Host → server: host tunnel with separate launch/runner token checks; sharing does
  not replace those checks (`omnigent/server/routes/host_tunnel.py`).
- Project/prompt → runner tools: untrusted data crosses execution authority;
  framework policy and authoritative spec resolution must precede mutation.
- Builder → installed executable: Authenticode publisher and timestamp verification
  is a required release gate; local unsigned builds do not establish this boundary.

#### Diagram

```mermaid
flowchart LR
  User --> Desktop
  Desktop --> Backend
  Browser --> Backend
  Backend --> SQLite
  Host --> Backend
  Project --> Runner
  Runner --> Host
  Runner --> Provider
  Builder --> Desktop
```

## Assets and security objectives

| Asset | Why it matters | Objective |
|---|---|---|
| Provider and runner secrets | Spend and execution authority | C/I |
| Projects and conversations | Private source and user data | C/I |
| Task/reservation ledger | No duplicate mutation or false completion | I/A |
| Installed executable | Trusted code execution | I |
| Consent records | Traceable sharing authorization | I |

## Attacker model

### Capabilities

Untrusted repository instructions, hostile web content, unauthenticated network
requests, compromised remote workers, and processes running as the desktop user.

### Non-capabilities

A network attacker cannot normally connect to loopback. Windows administrator or
same-user arbitrary filesystem access can replace configuration and tokens; the
application does not claim to sandbox that account. A valid worker token does not
grant arbitrary user identity or server-observed completion authority.

## Entry points and attack surfaces

| Surface | How reached | Boundary | Notes | Evidence |
|---|---|---|---|---|
| Bind address | CLI launch | Network/server | Local header auth refuses non-loopback | `_apply_bind_auth_defaults` |
| Sharing settings/grants | HTTP | User/data | Separate consent files ignore legacy settings | `server/sharing_settings.py`, `routes/sharing.py` |
| Remote workspace path | Session metadata | Host/server | POSIX and Windows shapes normalized independently | `workspace_sharing_blocked` |
| Host tunnel | WebSocket | Host/server | Separate token authentication | `routes/host_tunnel.py` |
| Tool results | Runner dispatch | Data/execution | Framework policy and durable task evidence | `runner/tool_dispatch.py` |
| IPC and navigation | Electron renderer | Web/native | Existing sender and URL gates | `web/electron/src` |
| Installer/update | Build/distribution | Publisher/machine | Updater disabled; signatures still required | `web/electron/package.json` |

## Top abuse paths

1. Network caller → exposed local header fallback → user impersonation and execution.
2. Old upstream sharing configuration → accidental enablement → private session disclosure.
3. POSIX home path on Windows server → incorrect path normalization → broad file sharing.
4. Stolen runner token → forged host activity → task integrity or execution compromise.
5. Malicious prompt/tool output → authority confusion → unapproved mutation.
6. Hostile web content → privileged IPC → local file/process access.
7. Modified unsigned installer → user launch → arbitrary code execution.
8. Same-user process → read token/config files → local identity compromise.

## Threat model table

| ID | Source | Prerequisites | Action | Impact | Assets | Controls | Gaps | Mitigation | Detection | Likelihood | Severity | Priority |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| TM-001 | Network | Unsafe bind | Use local fallback | Execution | Projects | CLI refuses unsafe bind | Alternate custom entrypoints require review | Enforce same launch contract | Startup refusal | low | high | high |
| TM-002 | Legacy config | Upgrade | Enable links implicitly | Disclosure | Conversations | Versioned consent files, off defaults, strict confirmation, fsynced consent intent | Existing grants survive until revoked | Review grants before deliberate enablement | `desktop-sharing-audit.jsonl` | low | high | high |
| TM-003 | Worker path | Cross-OS host | Share home/root | Disclosure | Files | Host-independent POSIX/Windows path checks | Unusual home layouts need explicit policy | Restricted sharing tier | Grant refusal | medium | high | high |
| TM-004 | Remote worker | Token theft | Impersonate host | Execution | Tokens/tasks | Host tunnel auth, observed provenance | Compromised authorized host remains powerful | Revoke compromised credentials | Host/runner identity mismatch | medium | high | high |
| TM-005 | Project/prompt | Tool execution | Override authority | Mutation | Projects | TOOL_RESULT policy, durable admission, confirmed child cache | Model outputs remain untrusted | Fail closed and reconcile uncertain work | Task checks/reservations | medium | high | high |
| TM-006 | Web content | Renderer reach | Call privileged IPC | Execution | Files | Existing sender/navigation gates | Electron isolation must be regression-tested | Keep origin/sender validation | IPC refusal | low | high | high |
| TM-007 | Distributor | Unsigned package | Replace executable | Execution | Entire account | Updater disabled | Trusted certificate unavailable at review | Sign and verify complete install chain | Signature gate | medium | high | high |
| TM-008 | Local process | Same account | Read/write tokens | Impersonation | Secrets | Restricted token ACL; loopback | Same-user account is trusted, no sandbox guarantee | OS account isolation | OS security telemetry | medium | high | medium |

## Criticality calibration

Critical: remote pre-auth arbitrary execution or silent malicious signed update.
High: broad session disclosure, forged execution authority, unsafe unauthenticated bind.
Medium: same-account token misuse, bounded denial of service, audit availability loss.
Low: non-sensitive version disclosure or harmless rejected requests.

## Focus paths for security review

| Path / executable gate | Reason | Threats |
|---|---|---|
| `tests/server/test_desktop_security_defaults.py` | Real default/consent route, audit, unsafe bind and Windows paths | 001–003 |
| `tests/server/routes/test_sessions_sharing_mode.py` | Hosted sharing and cross-host POSIX path regression | 002–003 |
| `tests/server/integration/test_host_tunnel_route.py` | Host authentication stays independent | 004 |
| `tests/runner/test_tool_result_policy.py`, `test_runner_tool_policy_gate.py` | Tool-output authority | 005 |
| `web/electron/test` | Full sender/navigation/token/updater regression | 006–008 |
| Release Authenticode and isolated install gates | Require valid publisher and timestamp on exact artifact | 007 |

## Notes on use

Runtime boundaries and build trust are evaluated separately. The tests above are
executable gates, not proof of all attack resistance. Consent audit records authorized
intent before settings writes so an audit failure blocks enablement; they do not claim
atomic completion of both settings. Same-user compromise and trusted signing remain
explicit residual risks. Reassess before adding remote public hosting or an updater.
