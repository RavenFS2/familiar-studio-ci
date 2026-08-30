---
name: startup-council
description: Start a nontrivial project with a coordinator COUNCIL instead of a solo plan - fingerprint the task, spawn co-coordinators for blind assessments, debate, record a decision that preserves dissent, and validate every stage with the deterministic checker before advancing.
---

# startup-council — a team of coordinators, not one

For anything bigger than a trivial request, you do not plan alone: you chair a
council. Co-coordinators assess the task blind (without seeing each other),
then debate, and you record a decision that preserves every objection. Each
stage produces a JSON receipt that MUST pass the deterministic checker before
you may advance — the checker's verdict is the gate, not your own judgement.

The checker is `python -m omnigent.orchestration.checker --kind <kind>` via
`sys_os_shell`, reading one JSON document from a file (`--file`) or stdin.
Exit 0 = clean, 1 = rejected (fix and re-run), 2 = malformed JSON,
3 = DEGRADED (legal only after you tell the user why). Keep every receipt
under `.fs-council/` in the working directory.

## Procedure
1. **Fingerprint.** Write `.fs-council/fingerprint.json` with the axes
   `intent, complexity, risk, novelty, requires_mutation, external_effects,
   parallelizable, expected_artifacts` — honestly; the mapping to a tier is
   code, not your call. Run
   `python -m omnigent.orchestration.checker --kind fingerprint --file .fs-council/fingerprint.json`.
   The report names the tier and the council size (`governance_core`). Tier
   `solo` → skip this skill and work normally. Otherwise proceed.
2. **Assemble the council.** Pick co-coordinator seats per the report's
   `governance_core` — `leads`/`architects` are the starting seats (you are
   the chair and one of the leads), `max_*` bound later expansion. Seats MUST
   span at least two model families when two are available (`claude_code` is
   Anthropic-family, `codex` is OpenAI-family); if only one family can boot,
   the composition is DEGRADED — say so to the user before continuing.
3. **Blind round.** Dispatch every co-coordinator seat in the SAME turn with
   `sys_session_send(agent=..., title="council-<seat>-assess",
   args={purpose: "explore", input: "<the goal + constraints>. You are a
   read-only council assessor. Return a structured proposal: scope, risks,
   skills needed, parallel cells, failure modes, rough roster. Do NOT
   coordinate with anyone and do NOT edit anything."})`. Do NOT include any
   other seat's output. Write your own proposal to
   `.fs-council/proposal-chair.md` BEFORE reading theirs. End the turn;
   collect proposals via `sys_read_inbox`.
4. **Debate.** Send each seat the other proposals and ask for a rebuttal:
   stance `agree`, `object`, or `amend`, referencing proposal ids. One or two
   rounds is enough; a seat's last stance is final.
5. **Decision.** As chair, write `.fs-council/debate.json` recording the
   composition, every proposal (round 1, `declared_inputs: []`, exactly one
   per seat), every rebuttal (every non-chair seat must state a final
   stance), and your decision: adopted proposal ids, rationale digest, and a
   `dissents` entry for EVERY seat whose final stance was `object` — dissent
   is preserved, never erased. Copy `required_leads` / `required_architects`
   from the fingerprint report's `governance_core` into the payload so a
   too-small council cannot pass. If a different-family seat still objects,
   you must set `escalate_to_user` or `expansion_requested` (grow the council
   within the `max_*` bounds and repeat from step 3). Validate with
   `--kind council_debate`; loop on any rejection.
6. **Blueprint.** Turn the adopted proposal into
   `.fs-council/blueprint.json`: roster seats with `role_key`,
   `provider_family`, `mutation_class` (`none` for every lead/architect/
   reviewer/critic — leadership is read-only), one exclusive `scope` per
   writer, `effort` (`low..xhigh` only), a `reason` per seat, and
   cross-family `review_bindings`. Validate with `--kind team_blueprint`.
7. **Chain check, then preview to the user.** Bundle the whole startup into
   `.fs-council/startup-chain.json` (`fingerprint`, `composition`,
   `proposals`, `rebuttals`, `decision`, `blueprint`) and validate with
   `--kind startup_chain` — it re-derives the tier and council minima from
   the fingerprint itself, so nothing you forgot to copy can shrink the
   council. Only after exit 0 (or a user-acknowledged 3), show the tier, the
   council's decision WITH its dissents, and the validated blueprint. Worker
   provisioning is a user gate: do not spawn the worker fleet until the user
   approves the blueprint.
8. **Run.** Only then dispatch workers per the blueprint — one writer per
   scope, cross-family review per binding, verified results only.

Throughout, keep ONE protocol record in `.fs-council/protocol.json` and
advance it with a `--kind protocol_transition` check before entering each
stage — this is mandatory, not optional: the state machine is what rejects a
skipped stage, and the two provisioning transitions require
`"user_gate": true`, which you may set ONLY after the user's actual approval
in chat (never on your own authority).

## Notes
- The council costs a few extra turns. That is the point: two independent
  strong opinions before a single worker is spawned is cheaper than one
  confident wrong plan executed by twenty workers.
- Never let a council seat write code or files: council seats are evaluative
  and strictly read-only; workers write.
