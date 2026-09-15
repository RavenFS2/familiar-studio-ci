# Familiar Studio

Verified: 2026-09-13.

Familiar Studio is a personal Windows platform for AI-assisted development,
derived from [Omnigent](https://github.com/omnigent-ai/omnigent). It combines an
Electron interface, a Python server, durable tasks and multiple agent harnesses.
The supported deployment for this fork is one Windows desktop server, with an
optional Ubuntu WSL host for harnesses that require tmux.

## Install and run this fork

Use the **Familiar Studio Windows installer built from this repository**, or the
existing **Familiar Studio** desktop shortcut. Upstream Omnigent installers,
the `omnigent` package on PyPI and the upstream macOS download install a different
product. This repository does not publish a Familiar Studio package on PyPI.

The packaged desktop serves its UI and API on `http://127.0.0.1:16767`.
It owns the backend startup and launch token. Open the app through its shortcut;
starting another server against the same store is unsupported.

- Database: `%APPDATA%\Familiar Studio\backend\chat.db`.
- Configuration: `%APPDATA%\Familiar Studio\backend\config\config.yaml`.
- Optional WSL host: Ubuntu-24.04 connects to the Windows server; it is not a
  second server or database. Provider logins are separate on Windows and WSL.

The source distribution and Python import namespace remain `omnigent` for
compatibility with the inherited CLI, SDKs and packaging tools. This is an
internal compatibility identifier, not an instruction to install upstream.
Package metadata marks this personal fork as private and non-publishable.

## Build from source

Source: [RavenFS2/familiar-studio-platform](https://github.com/RavenFS2/familiar-studio-platform)
(repository access required). On the maintained development machine the canonical
checkout is `C:\FamiliarStudio-build`, branch `fix/windows-personal-release`.

Prerequisites include Python 3.12+, Git, Node.js and pnpm. Follow the repository's
[development setup](CONTRIBUTING.md) and [Windows release runbook](scripts/desktop_release_build.ps1).
The release script has machine-specific defaults: review its preflight and provide
`-RepoRoot` for a different checkout. Building requires the configured Python
packaging environment and frontend dependencies; this is not a one-command clean
machine installer.

After stopping the desktop and acquiring the shared build ownership:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\desktop_release_build.ps1 -IncludeInstaller
```

This produces the Windows application and installer under `web\electron\dist`.
Back up the installed backend/store before replacing a build. After launching via
the shortcut, verify `/health`, the UI root and `/v1/info.build_commit` against the
source SHA. Source tests alone do not prove that an installed build contains a fix.

## How work is tracked

Workspace-changing worker turns require a resolved framework tool surface and a
durable `task_declare` → `task_check` → `task_close` lifecycle. Worker attempts
join the active parent task when they start; a parent cannot succeed over open
child tasks. Missing evidence or dependencies require attention, not fabricated
completion. These are application checks, not an operating-system sandbox.

Open **Результаты** to inspect task acceptance, evidence provenance and recovery
reasons. A successful agent response, a busy session and a verified task are
different facts. Historical reported successes remain reported successes.

Delivery receipts require runner-observed files, a task-backed self-check and
independent review before readiness. See [delivery verification](docs/trusted-delivery.md)
and [project results and recovery](docs/project-result-verification.md). An observed
file or passing command only proves its declared criterion; it does not establish
general correctness or authorize a merge.

## Trust boundary

This deployment is intended for trusted personal projects on loopback. Windows
Job Objects contain process trees and constrain resources; they **do not isolate
filesystem or network access**. A launch token protects the local server boundary,
not the entire host from arbitrary code run by an agent.

Untrusted repositories, multi-user service and public network hosting require a
separate isolation and authorization design. The supported desktop configuration
does not claim those deployment guarantees. Do not expose port 16767 publicly.

## Development and attribution

Use focused tests for the changed subsystem and the repository lint/size/
reachability gates. State and build ownership on the maintained machine live in
`D:\Raven CLI\LANES.md` and `D:\Raven CLI\BUILD-LEDGER.md`.

Inherited SDK, cloud-provider and cross-platform code remains available for
development; source presence does not establish a supported Familiar Studio
feature. Integration requires an exercised consumer, packaged-build proof and
target-host verification.

Licensed under [Apache 2.0](LICENSE). Upstream authorship and notices are retained.
Report fork-specific installation and runtime problems to this repository's
maintainer, with the source/build SHA and a redacted reproduction.
