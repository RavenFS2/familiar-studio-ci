# GitHub Education capabilities for Familiar Studio

**Date:** 2026-09-15
**Status:** Approved; source implementation complete pending final verification
**Delivery:** Source-only; no build, install, restart, store mutation, remote write, or live claim

## Goal

Use the owner's activated GitHub Education benefits in Familiar Studio through
three honest surfaces:

1. a GitHub Copilot-backed coding worker;
2. a narrowly scoped, read-only GitHub MCP toolset for the `fs-lead`
   coordinator;
3. project capability memory that distinguishes an entitlement from a usable
   and live-verified integration.

The change must not store credentials in source, prompts, transcripts, command
arguments, or project memory. It must not claim that source configuration is
available in the packaged desktop.

## Current state

- Canonical source already implements `harness: copilot`, Copilot onboarding,
  keychain references and focused tests.
- `examples/fs-lead` currently registers six workers and no Copilot worker.
- The bundle currently has no GitHub MCP server declaration and does not apply
  the existing `omnigent.policies.builtins.github.github_policy` guard.
- The current machine has Docker CLI, but no `gh` command, no ambient GitHub or
  Copilot token, and no `github-copilot-sdk` in the development Python
  environment.
- GitHub Education activation was reported by the owner. It is not yet a live
  Familiar Studio observation.
- Bundle `memory/` is a one-time seed for a fresh agent memory home. Updating
  source memory does not rewrite an existing live agent's durable memory.

Focused baseline on `9f94e2aa3039f04a3f25c782a3e5b0f9a073cdc6`:

- `tests/spec/test_fs_lead_example.py` plus
  `tests/onboarding/test_copilot_auth.py`: 35 passed;
- Copilot-filtered `tests/onboarding/test_harness_readiness.py`: 1 passed;
- the wider readiness file has five unrelated machine-sensitive failures for
  `cursor-native` and `opencode-native`; they are outside this scope.

## Capability state contract

Every external capability has one of these states:

| State | Meaning | May the coordinator dispatch/use it? |
|---|---|---|
| `entitled` | The owner or provider says the account has the benefit. | No |
| `configured` | Required dependency and secret reference resolve. | No |
| `live_verified` | A current minimal call succeeded with observed identity and timestamp. | Yes, within policy |
| `unavailable` | A required dependency, entitlement, credential, quota, host, or policy gate failed. | No |

State is monotonic only within one verification attempt. A later auth, quota,
dependency or provider failure moves the current observation to `unavailable`;
memory must not preserve a stale `live_verified` claim as current truth.

Source files may record only stable instructions and the owner-reported
`entitled` fact with its date. `configured` and `live_verified` are runtime
observations and require evidence from the current installation.

## Component 1: Copilot worker

Add a seventh `fs-lead` child named `copilot` using the existing Omnigent
Copilot harness. The worker configuration:

- omits an explicit model so GitHub performs auto model selection;
- uses the same bounded IMPLEMENT / REVIEW / EXPLORE task contract and shell
  guardrails as the other coding workers;
- obtains authentication only through the existing Copilot onboarding/keychain
  resolution path;
- is not counted as an independent vendor-family reviewer unless the current
  attempt contains platform-observed model/provider identity sufficient to
  prove independence from the producer;
- is removed from an executable wave by readiness/admission when the SDK,
  credential, quota, or Copilot backend is unavailable.

This matches GitHub's current restriction that Copilot Student uses auto model
selection only. The design does not assign a hard-coded model identity to the
worker and does not infer model provenance from the `copilot` worker name.

Official references:

- [Copilot Student access](https://docs.github.com/en/copilot/how-tos/copilot-on-github/set-up-copilot/enable-copilot/set-up-for-students)
- [Supported Copilot models and Student auto-selection](https://docs.github.com/en/copilot/reference/ai-models/supported-models)
- [Copilot SDK authentication](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate)

## Component 2: read-only GitHub MCP toolset

Add the official local GitHub MCP Server to the `fs-lead` bundle through its
existing `tools/mcp/*.yaml` discovery path. The initial surface is deliberately
read-only:

- image: `ghcr.io/github/github-mcp-server`, pinned to immutable release
  `v1.12.1` rather than `latest`;
- transport: stdio through Docker;
- toolsets: `context,repos,issues,pull_requests,actions`;
- `GITHUB_READ_ONLY=1` and `GITHUB_LOCKDOWN_MODE=1`;
- credential passed to the container only through
  `GITHUB_PERSONAL_ACCESS_TOKEN` in the subprocess environment;
- no token value in YAML, args, memory, logs, or evidence.

The root coordinator receives the toolset for repository, PR and CI inspection.
Child tools remain isolated in Agent Spec v1, so this first wave does not
silently grant the GitHub credential to every worker. A later write-capable or
worker-specific GitHub surface requires a separate scope, repo allowlist and
explicit policy design.

Apply the existing `github_policy` at the bundle root with `read_all: false` and
`read_repos: [RavenFS2/familiar-studio-platform]`. Keep `write_repos` empty and
destructive operations disabled. The MCP server's read-only mode is one fence;
the Omnigent GitHub policy is the second. Lockdown reduces untrusted public
repository content but is not treated as an authorization boundary.

Official references:

- [GitHub MCP Server](https://github.com/github/github-mcp-server)
- [Read-only mode and toolsets](https://github.com/github/github-mcp-server#read-only-mode)
- [Local OAuth and token handling](https://github.com/github/github-mcp-server/blob/main/docs/oauth-login.md)

## Component 3: capability memory

Add a concise capability section to the `fs-lead` memory seed and coordinator
prompt. It records:

- owner-reported GitHub Education activation on 2026-09-15 as `entitled`;
- Copilot worker and GitHub MCP prerequisites;
- the four-state contract above;
- the rule that Codespaces, Actions allowance, Packages, Azure, Heroku,
  MongoDB, Sentry and other partner benefits are resources or entitlements, not
  executable agent tools until a consumer and current live check exist;
- a prohibition on storing secret values in memory.

Because bundle memory is only a first-run seed, the live-delivery phase must
later update the existing durable project memory through the normal
`memory_manage`/provenance path. That operation is excluded from this source
delivery.

## Data flow

### Copilot worker

`fs-lead dispatch` -> durable Task and admission -> Copilot readiness ->
keychain token resolution -> Copilot SDK turn -> observed response/model usage
-> task evidence and delivery receipt.

Failure before a verified SDK turn is `unavailable`; it must not be replayed on
another model under the same claimed identity without a new admitted attempt.

### GitHub inspection

`fs-lead GitHub read request` -> Omnigent policy -> MCP server read-only tool ->
GitHub authorization -> bounded result -> normal tool-result and prompt-
injection handling.

Missing Docker, stopped Docker engine, missing token, insufficient repository
permission, schema drift, timeout and GitHub rate/quota failures all produce an
explicit unavailable result. They do not fall back to an ungoverned `curl` or
invent a result from memory.

## Testing and acceptance

Implementation begins with focused RED tests and is accepted at source level
only when all of the following hold:

1. Bundle parsing discovers exactly seven registered workers including
   `copilot`; the worker uses `harness: copilot` and has no explicit model pin.
2. The Copilot worker retains the same task lifecycle and safety policy
   declarations as peer coding workers.
3. Bundle parsing discovers one GitHub stdio MCP server with the pinned image,
   exact read-only/lockdown environment and limited toolsets.
4. No secret literal exists in the changed files; only an environment
   reference is present.
5. `github_policy` allows reads only for
   `RavenFS2/familiar-studio-platform`, denies other repositories, and denies
   every structured write in the configured surface.
6. Capability memory and prompt contain all four states and never call an
   entitlement or source declaration live availability.
7. Existing Copilot auth/readiness tests, fs-lead spec tests, GitHub policy
   tests, bundle parity, relevant lint/type checks and `git diff --check` pass.
8. The delivery receipt says source-only. It does not claim SDK installation,
   MCP image availability, configured auth, package inclusion, agent
   registration, or a live call.

## Later live-delivery gate

This specification does not authorize the later gate. When separately
authorized, live delivery must:

1. install/package the Copilot extra and the pinned GitHub MCP dependency;
2. obtain credentials through an out-of-band interactive setup or keychain
   flow without exposing values;
3. rebuild/reinstall/restart under the shared lock;
4. re-register the updated `fs-lead` bundle;
5. run one minimal Copilot worker response and one allowed GitHub repository
   read plus one policy-rejected out-of-scope operation;
6. update existing durable project capability memory with current evidence;
7. separately prove canonical source, packaged files and live runtime SHA.

Only after those checks may either integration be marked `live_verified`.

## Non-goals

- Turning Copilot Student credits into Codex or OpenAI API credits.
- Adding Azure, Heroku, Appwrite, MongoDB, Sentry, Datadog or other partner API
  adapters in this wave.
- GitHub repository mutation, workflow triggering, PR creation or merging.
- Changing GitHub account settings, billing, budgets, organization ownership or
  repository visibility.
- Building, installing, restarting, updating the live store/config, merging or
  pushing during this source-only delivery.
