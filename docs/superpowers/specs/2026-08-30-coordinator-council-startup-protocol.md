# Coordinator council kernel + project startup protocol (slice 1)

**Status:** Implementation slice under lane `FS-COORD-COUNCIL-01`
**Date:** 2026-08-30
**Base:** `platform/main` at `0978957716677fc2f9765d1ee07fbdda215d8445`
**Design lineage:** the approved
`2026-08-03-universal-multimodel-team-orchestration-design.md`
(coordination workspace), §"Team Creation Protocol", §"Universal Task and
Team Composer", §"Team Blueprint Contract". This slice reimplements the
council/startup subset against this repository's own conventions
(`omnigent/orchestration/artifact_bound_delivery_gate.py` is the style
precedent: pure, deterministic, fail-closed, immutable types, reason
codes in one canonical priority order).

## Problem

Familiar Studio today has exactly one coordinator per project, and its
entire coordination behaviour lives in prompt prose
(`examples/polly/config.yaml`, `examples/fs-lead/config.yaml`). There is
no code-level notion of a coordinator team, no startup protocol, no
debate/dissent record, and no deterministic validation of any of those.
The target design requires a governance core of at least two
coordinators (leads + architects) that assess blindly, debate with
preserved dissent, and emit a validated team blueprint before workers
are provisioned.

## This slice (pure kernel only)

New modules under `omnigent/orchestration/`, all pure and I/O-free:

1. `task_fingerprint.py` — typed task fingerprint axes and the
   deterministic mapping to an orchestration tier
   (`solo` / `advisory_council` / `orchestrated_project`) plus the
   governance-core sizing for that tier (2 seats minimum, `2+2` for an
   orchestrated project, expandable to `3+3`). Invalid axes fail closed
   to an invalid decision; ambiguity never silently selects a smaller
   tier.
2. `council.py` — council composition (seats, roles, chair,
   provider-family diversity with an explicit `DEGRADED` outcome when
   diversity is unavailable) and debate evaluation: one blind proposal
   per seat in round 1, referenced rebuttals in later rounds, a chair
   decision record that cannot erase dissent, and mandatory
   escalation/expansion when cross-family dissent stays unresolved.
3. `team_blueprint.py` — immutable blueprint versions with a roster of
   seats (role key, capability, provider family, mutation class, scope,
   effort, reason) and the compile-reject rules from the target design:
   forbidden efforts (`max`/`ultra`/`ultracode`), read-only leadership
   and evaluative roles, one writer per scope, seat reasons required,
   independent cross-family review bindings.
4. `startup_protocol.py` — the startup state machine
   `fingerprint → bootstrap_draft → bootstrap_preview →
   bootstrap_provision → assess → debate → blueprint →
   blueprint_preview → worker_provision → run → archive`, with
   user-gated preview→provision transitions, evidence-required
   transitions, a debate→bootstrap_draft expansion loop, and a
   run→blueprint replan loop. Transitions are pure: they return a new
   immutable record or a fail-closed decision.
5. `checker.py` — a stdlib-only `python -m
   omnigent.orchestration.checker` entry that reads one JSON document
   (fingerprint / council debate / team blueprint / protocol
   transition / **startup chain** — the whole startup in one document,
   with tier and council minima derived by code via
   `startup_chain.py`), runs the matching evaluator, prints a JSON
   decision, and exits nonzero unless the decision is clean. This is how a live
   chair coordinator validates its own council receipts today, without
   any server/runner change.

Plus one reference chair-orchestrator bundle, `examples/fs-council/`
(chair config, two-vendor worker roster, and the
`skills/startup-council/SKILL.md` skill), that runs the protocol on
current platform primitives: co-coordinators are spawned as
children of the chair, blind round answers return through the normal
sub-agent inbox, and every stage artifact is validated through the
checker before the chair may advance.

## Explicit non-goals of this slice

- No peer-to-peer session messaging (today's `session_out_of_tree`
  child-only write gate is untouched); the chair mediates the council.
- No DB/store/migration, no REST routes, no OpenAPI change, no UI.
- No runner (`omnigent/runner/**`), server (`omnigent/server/**`),
  tools (`omnigent/tools/**`), or policies (`omnigent/policies/**`)
  edits — several of those paths are owned by other active lanes.
- No provider routing/cooldown (that is FS-OMNI-09's design).
- No install/merge/push/release/`LIVE-RUN`.

## Verification

TDD per module: honest RED first, then minimal GREEN; focused
`tests/orchestration/**` suite plus the existing delivery-gate tests
stay green; Ruff check/format and canonical Pyrefly on the touched
files; `git diff --check` clean. Windows baseline failures elsewhere in
the tree are out of scope and are not masked.
