# Familiar Studio desktop identity and update safety plan

**Goal:** Prevent Familiar Studio from contacting or installing upstream
Omnigent desktop updates and give the desktop an owned package/protocol
identity without breaking legacy links.

**Architecture:** Keep the existing updater boundary but add one immutable
product-capability gate at composition time. Remove every baked publish feed.
Treat deep-link schemes as a small shared allowlist consumed by parser and main
ingestion while preserving the existing navigation/consent pipeline.

**Tech stack:** Electron, Node.js built-in test runner, electron-builder JSON.

### Task 1: Establish failing product-contract tests

**Files:**

- Modify: `web/electron/test/desktop_updater.test.js`
- Modify: `web/electron/test/deepLink.test.js`
- Modify: `web/electron/test/main.test.js`

Add assertions for disabled packaged/manual updater behavior, safe defaults,
Familiar Studio metadata with no publish provider, both protocol schemes in
the parser, argv ingestion, runtime registration, and build manifest. Run only
these tests and retain the expected RED failure output.

### Task 2: Disable the update capability and remove feeds

**Files:**

- Modify: `web/electron/src/desktop_updater.js`
- Modify: `web/electron/src/main.js`
- Modify: `web/electron/package.json`
- Delete: `web/electron/dev-app-update.yml`

Add `updatesEnabled: false` at the main-process composition seam, require it in
all updater feed actions, normalize defaults to off, set `build.publish: null`
to suppress electron-builder repository inference, and replace upstream package
metadata. Run the focused updater tests until GREEN.

### Task 3: Migrate deep links with compatibility

**Files:**

- Modify: `web/electron/src/deepLink.js`
- Modify: `web/electron/src/main.js`

Accept and register `familiarstudio` plus legacy `omnigent` from one shared
scheme definition. Ensure cold argv, second-instance argv, and `open-url` all
reach the unchanged queue and trust flow. Run focused deep-link/main tests.

### Task 4: Verify and prepare source integration

Run the relevant Electron suite, formatting/static checks used by this package,
`git diff --check`, an upstream-string scan over release configuration, and an
exact diff review. Rebase on the latest clean canonical HEAD, rerun focused
gates, commit a clean branch, and source-merge when ownership remains clear.
Do not build, install, restart, or touch runtime state in this task phase.
