---
name: diagram-design
description: >-
  YOU load this before drawing architecture, flow, sequence, or state
  diagrams. Output self-contained HTML+SVG. Never Mermaid. The owner
  never names this skill.
license: Complete terms in LICENSE.upstream.txt
---

# FS wiring

Consumer: omni / Jarvis / `fs_design` when the reply needs a schematic.
You call `load_skill`. Do not wait for `/diagram`.

If a paragraph or table is enough, do not draw.

FS tokens (not upstream coral): paper `#f5f5f5` (dark `#0a0812`), ink
`#2d3142`, muted `#4f5d75`, **one** focal `#c9a227` (brand gold, ≤2
nodes). System UI + Geist Mono if present; no Google Fonts required.

Do not vendor the 38 type files, draw.io/excalidraw importers, or
`~/.claude` plugins.

Upstream: `cathrynlavery/diagram-design` `skills/diagram-design` at
`8d8b2993ee2256ee7dfc0eeb3b5713aba3b60792` (MIT). Rules below are a
short derivative, not the full type catalog.

# Diagram design

**Highest-quality move is deletion.** One idea per node. Coral/gold is
editorial, not a flag. Target ≤9 nodes, ≤12 arrows, ≤2 focal nodes.
Split overview + detail if over budget.

## Types we use in FS

| Showing | Type |
|---|---|
| Components + trust boundaries | architecture |
| Decisions / branches | flowchart |
| Messages over time | sequence |
| States + guards | state |

Do not emit Mermaid fences. Redraw content as SVG. Orthogonal elbows
(`r=8`); never diagonal lines between off-axis nodes. Draw arrows
**before** boxes. Arrow labels sit on an opaque paper mask, 6–10px off
the stroke. Legend is a bottom strip, not inside the canvas. No shadows.
Radius 4–8px.

## Output

One self-contained `.html` with inline SVG. `<svg role="img">` with
prefixed `<title>` and `<desc>` (content, not geometry). 4px grid for
coords, sizes, gaps.

## Taste gate (before send)

- Table/paragraph would not do the same job
- Gold on ≤2 elements
- No overlapping connectors; fan attach points ≥12px
- No connector behind a non-endpoint box (else dashed transit)
- Would a reader still understand if you removed one node?
