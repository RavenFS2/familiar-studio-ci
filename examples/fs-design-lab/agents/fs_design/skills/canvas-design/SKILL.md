---
name: canvas-design
description: >-
  Create a static visual (poster, art, cover) from a short design philosophy.
  Express it as HTML then capture PNG via Playwright MCP. Use for art objects,
  not for restyling the Familiar Studio shell.
license: Complete terms in LICENSE.upstream.txt
---

# Canvas design (Familiar Studio)

Upstream: `anthropics/skills` `canvas-design` (Apache-2.0). This bundle does
**not** include `canvas-fonts/`. Do not look for it.

## When

User wants a poster, cover, visual identity board, or art object as PNG/PDF.
Not for ChatPage CSS.

## Two steps

1. **Philosophy** (markdown): name a 1–2 word movement, 4–6 paragraphs on
   space, color, rhythm, hierarchy. Minimal text in the final art. Stress
   craftsmanship. Do not copy living artists.
2. **Expression**: one page, 90% visual. Build a single HTML file with the
   philosophy, then serve its directory on a scoped loopback HTTP port and
   capture it with Playwright MCP (`browser_navigate`, then
   `browser_take_screenshot` full page). Never use `file://`; Playwright MCP
   blocks it by default.
   If Playwright is down: `PLAYWRIGHT_MCP_UNAVAILABLE` and still deliver the
   HTML.

## Constraints

- Text is sparse and part of the composition.
- Nothing overlaps; real margins.
- Second pass: refine existing elements, do not pile on decorations.
- Output: philosophy `.md` + HTML + screenshot PNG when MCP works.
