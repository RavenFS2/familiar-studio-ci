---
name: figma-handoff
description: >-
  Parse a Figma URL into file key and node id, then call Figma MCP
  get_figma_data / download_figma_images. Use whenever the user pastes
  figma.com/design/... or figma.com/file/...
---

# Figma handoff

PAT is already on the host. Never print it, never ask for it again.

## Parse the URL

Typical: `https://www.figma.com/design/<FILE_KEY>/<slug>?node-id=<NODE>`

- **FILE_KEY**: 22-ish char id after `/design/` or `/file/`.
- **node-id**: query `node-id` uses `-`; MCP/API often wants `:` (`123-456` → `123:456`).

Community files and FigJam use the same key slot. If the URL is only a
file (no node), fetch the file and ask which frame unless the dispatch
named one.

## Call MCP

Tool names from your schema (expected: `get_figma_data`, `download_figma_images`).
If they are missing: `FIGMA_MCP_UNAVAILABLE`.

1. `get_figma_data` with file key and node id (depth small first).
2. Download preview images only for the chosen frame, into the workspace
   (server writes under `D:\figma-mcp-images` by default — copy or reference,
   do not commit binaries unless asked).
3. Turn layout/tokens into a compact plan, then implement with
   `frontend-design` / `fs-ui-redesign` as the task requires.

The PAT cannot list every file in the account. No URL → no fetch. Ask for
the link; do not guess keys.
