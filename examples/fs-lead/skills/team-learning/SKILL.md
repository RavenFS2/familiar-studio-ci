---
name: team-learning
description: >-
  YOU call team_learning. First owner-facing turn: recall. On friction:
  record kind=friction. Owner never names this. Not teamai-cli.
---

# Team learning (TeamAI as an idea)

If `team_learning` is missing, report `TEAM_LEARNING_UNAVAILABLE` and
continue. Do not ask the owner to run a CLI.

## You invoke it

1. First reply to the owner this session: `recall` with a short query
   from their message (project name, error, repo). Use hits before
   repeating a known WHOCPA-class mistake.
2. When something fails (policy deny, cooldown, child fail, premature
   close, tool reject): `record` kind=`friction`, tags, one-line summary.
3. When a workaround worked: `record` kind=`win`.
4. Standing "never do X": kind=`rule`.

Do not wait for the owner to say "remember this". Talking to Jarvis is
enough.
