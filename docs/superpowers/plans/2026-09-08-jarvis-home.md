# Jarvis primary desktop Implementation Plan

> For agentic workers: implement the bounded UI slices with independent review.
> Проверено:2026-09-08. Lane FS-JARVIS-HOME-20260908.

**Goal:** Make the permanent Jarvis chat the primary Familiar Studio home, with
an expressive dedicated visual frame and side access to its council and team.

**Architecture:** Preserve the existing real ChatPage, composer, streaming,
permissions and project APIs. AppShell changes its chrome for the permanent
Jarvis session. A compact navigation opens one secondary section beside the
chat. Bare home resolves the permanent session; explicit ordinary new-chat and
session deep links remain available. No automatic project or model creation.

**Tech Stack:** React/TypeScript, existing Tailwind/theme tokens, React Query,
Vitest/Testing Library, native Electron screenshot and interaction checks.

## Constraints
- Existing dark Familiar Studio identity; prominent violet/blue restrained glow,
  readable typography and generous chat area; no synthetic metrics or fake agents.
- Default chat dominates. Council, coordinators, workers, projects, memory and
  events are secondary views; desktop keeps chat visible when one opens.
- Fixed Fable5.1 and Sol/Grok4.6/Opus5 identities unchanged.
- Loading/error/unconfigured Jarvis has an honest recovery/activation surface.
- Preserve draft/message state while changing secondary sections; accessible
  buttons, keyboard focus and narrow-screen dismissal; reduced-motion support.
- Legacy tools, settings, new ordinary chats and explicit deep links reachable.
- Production mutations in isolated worktrees; no backend/runtime edits.

## DAG and ownership
1. Root: App.tsx, AppShell.tsx and tests; JarvisHomePage; existing Sidebar and
   useNewSessionHotkey links to explicit ordinary new-chat path where required;
   JarvisSidebarEntry presentation/reuse if necessary. Contract: section state
   and callback handlers integrate independent UI components without remounting
   the actual chat on section changes.
2. governance_ui: new JarvisIdentityHeader, JarvisNavigation,
   JarvisWorkspacePanel, scoped stylesheet and focused tests. Contract exports:
   JarvisSection = council|coordinators|workers|projects|memory|events;
   header({profile,status?}), nav({section,onSelect,onOpenTools,onOpenSettings}),
   panel({section,profile,onClose}). Uses real profile/governance hooks only.
3. governance_state: read-only routing/deep-link and UX risks; no mutation.
4. governance_wait: independent exactdiff review after integration, functional
   acceptance tests and reported baseline comparison; no author approval.

## Verification and delivery
- Behavior tests first for root landing vs explicit new chat, direct chat links,
  side-section transitions and unchanged chat mount/draft; run focused suites.
- UI component behavior checks for real categories, empty/error/stale data and
  close controls; visual styling verified in actual desktop and narrow browser.
- Scoped lint/typecheck/build; no full local suite and no dependency installs.
- Review exact integrated SHA, resolve blocking findings, commit clean source.
- Fresh canonical/ledger/live invariant and idle pipeline ownership; backup,
  fast-forward, package, compare installed assets/stamp, native screenshot.
- Normal shortcut restart, close temporary diagnostic port, final invariant0,
  clean source/receipt/LANES+ledger and release build lock.
