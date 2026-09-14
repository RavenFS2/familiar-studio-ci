# Current Familiar Studio visual snapshot

Проверено: 2026-09-10. Extracted from `web/src/themePalettes.generated.css`
and `web/src/index.css` in worktree `grok/design-agent-loop-20260910`.
This is the **as-is** system a redesign must beat, not a target.

## Personality today

Desktop agent chrome: shadcn + Tailwind v4, system UI sans, Geist Mono.
Light mode is white/zinc with **purple primary `#5b2c9f`**. Dark mode is
near-black violet `#0a0812` with brighter purple `#7c3aed`. Brand gold
`#c9a227` is reserved (crest/wordmark moments), not used as a status color.

This is competent product chrome. It is also the default “AI studio / shadcn
dashboard” look. A radical redesign has to leave this purple-zinc kit, not
re-tint it.

## Light (default)

| Token | Value |
|---|---|
| background | `#ffffff` |
| foreground | `#27272a` |
| primary | `#5b2c9f` |
| accent | `#e8def8` |
| sidebar | `#f7f4fb` |
| border | `#e4e4e7` |
| brand-accent | `#c9a227` |
| radius-sm/md/lg | 4 / 6 / 8 px |

## Dark

| Token | Value |
|---|---|
| background | `#0a0812` |
| card | `rgba(26, 20, 40, 0.62)` |
| primary | `#7c3aed` |
| primary-on-surface | `#a78bfa` |
| sidebar | `rgba(14, 10, 22, 0.78)` |

## Type

- Sans: `ui-sans-serif, system-ui` (Segoe on this machine)
- Mono: Geist Mono Variable / JetBrains Mono
- Hero step: `--text-3xl: 32px / 36px`

## Surfaces that define the product

1. Jarvis home (`JarvisHomePage`) — first impression
2. Chat + composer + team/governance drawer (`ChatPage`, shell)
3. New project dialog
4. Settings / setup
5. Session list sidebar
6. Approval / permissions modals

## What a radical redesign should keep

- Dual host (Windows + Ubuntu-WSL) does not change pixels, but native vs
  web must stay one visual system.
- Light and dark both first-class.
- Mobile viewport already exists (`useIsMobileViewport`).
- Brand wordmark/crest assets — evolve, don't silently drop.
- Status colors (session active vs needs-response) must stay distinguishable
  from brand gold.

## What it should abandon

- Purple-as-primary if the new identity is not “violet SaaS”.
- Card-everywhere / identical radius on every panel.
- System-font-only if the new identity needs a distinctive display face
  (still subset/self-host; no surprise Google Fonts on air-gapped hosts
  without a fallback).
