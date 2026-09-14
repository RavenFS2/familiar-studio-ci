---
name: theme-factory
description: >-
  Apply or invent a named color/type theme for artifacts (landings, decks,
  mocks). Ten preset themes live in this skill's themes/ folder. Not a
  substitute for fs-ui-redesign when changing Familiar Studio chrome.
license: Complete terms in LICENSE.upstream.txt
---

# Theme factory (Familiar Studio)

Upstream: `anthropics/skills` `theme-factory` (Apache-2.0). Preset files are
vendored beside this skill (`themes/*.md`). There is no `theme-showcase.pdf`
in this bundle — describe palettes in text or render a small HTML swatch.

## When

Styling a **new artifact** (landing, poster HTML, report). For Familiar Studio
shell tokens use `fs-ui-redesign` first; only apply a factory theme to the
shell if the owner explicitly asked to leave the current purple-zinc kit.

## Presets (read the matching file before applying)

1. Ocean Depths — `themes/ocean-depths.md`
2. Sunset Boulevard — `themes/sunset-boulevard.md`
3. Forest Canopy — `themes/forest-canopy.md`
4. Modern Minimalist — `themes/modern-minimalist.md`
5. Golden Hour — `themes/golden-hour.md`
6. Arctic Frost — `themes/arctic-frost.md`
7. Desert Rose — `themes/desert-rose.md`
8. Tech Innovation — `themes/tech-innovation.md`
9. Botanical Garden — `themes/botanical-garden.md`
10. Midnight Galaxy — `themes/midnight-galaxy.md`

Use `read_skill_file` with those relative paths after `load_skill`.

## Process

1. If the user named a theme, read that file. If not, propose 2–3 that fit
   the subject (not all ten).
2. Wait for a choice unless the dispatch already picked one.
3. Apply hex + type consistently. Check contrast.
4. Custom theme: invent a named palette the same shape as the presets, show
   it, then apply.

Do not ship Anthropic orange `#d97757` as a "default accent" — that is a
known AI-slop tell (`frontend-design`).
