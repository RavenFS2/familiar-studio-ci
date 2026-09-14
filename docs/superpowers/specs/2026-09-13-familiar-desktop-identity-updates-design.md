# Familiar Studio desktop identity and update safety

## Context

The private Familiar Studio desktop is still packaged with Omnigent's public
application identity and update feed. A packaged build therefore has enough
configuration to contact `omnigent.ai` and offer an upstream artifact that is
not a Familiar Studio release.

## Decision

Until Familiar Studio has its own signed release channel, desktop updates are
an unavailable capability, not a user preference. The shipped main process
constructs the updater with the capability disabled. Packaged, development,
automatic, manual, download, install, and settings-mutation paths all use the
same capability gate. Missing or stale settings normalize to `none` and
`autoInstall: false`.

The package manifest explicitly sets `build.publish: null` (preventing
electron-builder from inferring a GitHub provider from repository metadata)
and the repository-local development update configuration is removed. A future
regression in the runtime gate therefore has no baked endpoint to consume. The
dormant updater implementation remains behind dependency injection so a future
signed Familiar Studio channel can be enabled deliberately with new release
evidence.

The desktop identity becomes Familiar Studio-owned:

- package name `familiar-studio-desktop-electron`;
- app id `studio.familiar.desktop`;
- Familiar Studio author and RavenFS2 repository metadata;
- Windows App User Model ID equal to the package app id.

`familiarstudio://` is the canonical deep-link scheme. `omnigent://` remains a
legacy alias for existing links and installed registrations. Both schemes are
declared in the build manifest, registered at runtime, accepted by cold/warm
argv ingestion, and parsed through the same trust and navigation decisions.

## Safety properties

1. Starting a packaged Familiar Studio build performs zero update checks.
2. A manual update action cannot reach `electron-updater` while the capability
   is disabled, regardless of persisted settings.
3. No package or development configuration names an Omnigent update endpoint.
4. Existing `omnigent://` links continue to work while new links can use
   `familiarstudio://`.
5. Protocol aliases do not change server trust, consent, or route validation.

## Verification

Focused Node tests cover the disabled packaged/manual paths, safe config
defaults, metadata and absence of publish providers, parser compatibility, and
main-process argv/runtime registration for both schemes. Existing updater and
deep-link suites must remain green. Packaging and live proof are deliberately
deferred to the final combined rebuild requested by the user.
