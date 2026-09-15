# Brief for a coming Familiar Studio visual overhaul

Проверено: 2026-09-10. Not an implementation. This is the packet a design
wave should open with. Owner: user. Agents execute only after a Figma file
URL or an approved token plan.

## Job of the product

Familiar Studio is a **local multi-agent workshop**, not a cloud chat site.
The UI must feel like a capable studio: projects, council, workers, evidence —
not a generic GPT box.

Audience: the owner (Саша) who runs real customer projects (WHOCPA) and
platform work on one desktop. Primary job of the shell: start a project,
see who is working, steer, approve, not get lost.

## Direction (proposal — confirm before build)

One distinctive identity, not a palette swap:

- **Subject:** a private atelier for agents — instruments on the bench,
  not a marketing landing.
- **Risk:** drop the purple-zinc shadcn default. Keep gold as a *rare*
  brand spark, not a fill.
- **Type:** pair a display face with the existing mono for logs/code.
- **Layout:** Jarvis home is a bench, not a blank composer. Chat is a
  work surface with a visible team, not a centered bubble column that
  could be any chatbot.

Confirm or replace this paragraph before any CSS lands.

## Pipeline the platform now has

1. Figma (PAT in AppData secret, MCP `127.0.0.1:18932`) — read frames
2. `load_skill frontend-design` — aesthetic protocol
3. `load_skill fs-ui-redesign` — which FS files to touch
4. Playwright (`127.0.0.1:18931`) — look at the result
5. Worktree-only product edits; live desktop rebuild is a separate owner act

## Inputs still needed from the owner

- Figma file URL for the new identity (file key). The PAT cannot list every
  file without a key.
- Whether gold `#c9a227` and the crest stay.
- Whether dark-first or light-first.

Until those exist, agents may only produce **token plans and mock HTML**,
not a live desktop restyle.
