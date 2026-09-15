# Familiar Studio desktop release gates

## Server admission ceilings

The server loads one immutable `admission_limits` snapshot when creating the
application. An absent section uses provider ceiling 1 and host ceiling 4.
An explicitly configured section must supply both positive integer defaults;
null, boolean, zero, negative and unknown settings refuse startup.

```yaml
admission_limits:
  default_provider_limit: 1
  default_host_limit: 4
  provider_accounts:
    provider:example: 2
```

Account keys come from the server-loaded worker specification, using the same
resolver as project governance. Client account/family values cannot create a
new quota bucket. An unknown worker or missing specification refuses admission.
The authorized actor supplies the host identity; missing identity refuses
admission. A host declaration or project request can tighten the applicable
server ceiling. Reservations remain durable across server restarts.

Change these settings in the operator-controlled server config, then restart
under the exclusive live lock. No credentials belong in this section. Verify
concurrent admission refusals before increasing limits. This document records
source behavior; signing, package and live results require separate receipts.

## Windows release signing

Release builds fail closed without `FAMILIAR_SIGN_CERT_SHA1` (public certificate
thumbprint) and `FAMILIAR_SIGN_PUBLISHER` (exact certificate subject). Optional
`FAMILIAR_SIGN_STORE` is `CurrentUser` or `LocalMachine`; private keys remain in
the Windows certificate store. Do not put PFX files, passwords or private keys
in this repository, argv, logs or evidence. Windows SDK SignTool is required.

The installed electron-builder 26 contract uses `win.signtoolOptions.sign`.
`afterPack` signs the backend before archive creation; the custom signing hook
signs/verifies the desktop, NSIS uninstaller and installer on their actual build
paths. The hook requires SHA256 and an RFC3161 timestamp. Every signature must
be `Valid`, match the expected publisher/thumbprint, contain a timestamp, and
pass `signtool verify /pa /all /tw`. The final build script verifies product
executables and the one current installer again. A failed hook fails packaging.

Reference: [electron-builder 26 signing options](https://www.electron.build/v26/docs/api/app-builder-lib.interface.windowssigntoolconfiguration/).

`scripts/desktop_release_build.ps1 -IncludeInstaller` is the release path.
`-UnsignedEngineeringBuild` explicitly produces an unsigned engineering artifact;
it never satisfies D5 or the signed-package D4 gate. This exception allows local
defect verification while external certificate provisioning is blocked. Release
mode clears any inherited engineering bypass. Both paths require clean source.

## Isolated install lifecycle acceptance

Use a disposable Windows VM/Sandbox with the previous verified installer and
the new exact-SHA installer. Do not perform destructive QA on the user's primary
profile. Record OS, package SHA256, publisher/thumbprint and timestamp, then:

1. Clean install and normal launch: UI root and API respond; live build SHA
   equals the canonical source and delivery ledger. Verify every installed EXE,
   including `Uninstall Familiar Studio.exe`, with `verify_windows_signatures.ps1`.
2. Seed synthetic store/config fixtures, close the app, upgrade from the prior
   package, and compare fixture hashes. Verify `familiarstudio://` targets the
   installed Familiar Studio EXE and a pre-existing `omnigent://` handler remains
   unchanged through install, first launch, upgrade and uninstall.
3. Verify `publish: null`, absent `app-update.yml`, and no upstream updater
   requests. Uninstall, then test rollback after a deliberately failed upgrade
   in a fresh VM snapshot; record exit codes and retained store/config hashes.
4. Only after all checks pass may the artifact be called a signed release.
   Missing certificate, VM, previous verified package or any failed lifecycle
   step remains an explicit blocker. No synthetic signature or agent report
   can replace these observed results.


## Personal Windows signing and isolated installer QA

The owner's 2026-09-14 scope is personal use, not public distribution. A
self-signed code-signing certificate, pinned by its SHA1 thumbprint and trusted
only in the owner's CurrentUser/Root store, is sufficient for this scope.
This is **local trust**, not a public CA or SmartScreen reputation claim.
The private key stays non-exportable in CurrentUser/My. Keep publisher and
thumbprint in FAMILIAR_SIGN_PUBLISHER/FAMILIAR_SIGN_CERT_SHA1; these identifiers
are public metadata. Never export a PFX or put a private key in CI artifacts.

For reproducible installer verification, dispatch the public CI mirror with
`windows_installer=true`, `paths=tests/test_setup_web_ui_build.py`, and a
previous verified mirror ref. The Windows job creates a fresh non-exportable
personal certificate in its disposable profile, builds previous and current
packages, and runs `qa/windows/verify_desktop_install.ps1`. This script refuses
to operate outside an explicitly selected GitHub-hosted Windows runner.
Windows protocol keys are installed and removed by `build/installer.nsh`;
NSIS does not consume `build.protocols`. Removal checks the current command
before deleting a key, preserving a handler subsequently owned by another app.
The historical pre-fix installer is checked after first launch; rollback is
followed by re-upgrade so final cleanup exercises the candidate uninstaller.
It verifies clean install, upgrade, protocol registration, real packaged
startup/SHA, a truncated-payload upgrade failure, rollback, uninstall, and
SQLite/config/data preservation. Tests do not use the owner's primary profile.

The one-day test artifact contains the **same candidate bytes that passed
installer QA**, its public certificate, publisher/thumbprint, binary hashes,
source/mirror SHAs, and step receipts. It contains no private key, user store,
release publication or updater feed. Deploy these exact bytes for dogfood;
do not rebuild a different binary and attribute the installer receipt to it.
Before trusting the public certificate, verify its digest and thumbprint against
the expected successful CI artifact, then verify all executable signatures and
hashes. The isolated job's signing private key is discarded with that runner;
a later build uses a new explicitly pinned personal certificate.

Mirror builds set `FAMILIAR_CI_MIRROR_BUILD=1` only in GitHub Actions. The build
hook validates the mirror's full source-commit trailer and SHA256 of every Git
product-tree entry (excluding only the substituted `.github/workflows/` files),
and refuses dirty or changed product trees. This preserves the canonical source
SHA in the package while retaining the different mirror checkout SHA in the
artifact receipt. Normal local builds continue to stamp their real Git HEAD.

The personal certificate created on the owner's machine can still sign local
engineering probes/builds. A locally rebuilt installer needs its own installer
receipt; it is not covered by a different CI binary's receipt.
