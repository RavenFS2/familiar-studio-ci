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
   package, and compare fixture hashes. Verify both protocol registry commands
   (`familiarstudio://`, `omnigent://`) target the installed Familiar Studio EXE.
3. Verify `publish: null`, absent `app-update.yml`, and no upstream updater
   requests. Uninstall, then test rollback after a deliberately failed upgrade
   in a fresh VM snapshot; record exit codes and retained store/config hashes.
4. Only after all checks pass may the artifact be called a signed release.
   Missing certificate, VM, previous verified package or any failed lifecycle
   step remains an explicit blocker. No synthetic signature or agent report
   can replace these observed results.
