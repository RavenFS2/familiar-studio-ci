---
name: webapp-testing
description: >-
  Verify a local UI with the platform Playwright MCP (browser_* tools), not
  standalone Python Playwright scripts. Use after building or restyling a page.
license: Complete terms in LICENSE.upstream.txt
---

# Web application testing (Familiar Studio)

Upstream: `anthropics/skills` `webapp-testing` (Apache-2.0). **Do not** write
`sync_playwright()` scripts or call `scripts/with_server.py` — those helpers
are not in this bundle. The platform already runs Playwright MCP on
`127.0.0.1:18931`. Use the MCP tool names from your schema (`browser_navigate`,
`browser_snapshot`, `browser_take_screenshot`, `browser_click`, …).

## When

After HTML/CSS exists, or when the user asks to check the running desktop
(`http://127.0.0.1:16767`). Load this skill before claiming the UI works.

## Procedure

1. If MCP tools are missing: stop and report `PLAYWRIGHT_MCP_UNAVAILABLE`.
2. Navigate to the real loopback URL (app, Storybook, or a scoped static HTTP
   server for a mock). Playwright MCP blocks `file://` by default, so never use
   a file URL. Wait until the snapshot is stable.
3. Snapshot / screenshot first (reconnaissance). Do not click blind.
4. Exercise the path a user would: click, type, open the changed route.
5. Check desktop **and** a narrow viewport if layout changed.
6. Report: URL, tools used, what you saw, failures. A screenshot path if the
   tool returned one.

## Do not

- Restart Familiar Studio or attach to WHOCPA to "get a better look".
- Hit production customer hosts.
- Invent selectors from source only when the page is a JS app — trust the
  snapshot.
---

Upstream decision tree (mapped to MCP): static HTML → still snapshot via MCP;
server already running → navigate; static mock → serve its directory on a free
loopback port; FS desktop down → say so, do not start a second desktop copy.
