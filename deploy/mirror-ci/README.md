# Public CI mirror

## Release baseline ratchet

Download all JUnit artifacts for the exact candidate and platform, then run:

```powershell
python qa/tools/check_release_baseline.py --platform windows artifacts/*.xml
```

Pass explicit report paths when the shell does not expand wildcards. Python
pytest uses `--junitxml=...`; Electron uses Node's `--test-reporter=junit`.
The initial baseline is empty: no existing failure is implicitly accepted.
Missing reports, unclassified or changed failures, expired exclusions and
obsolete entries fail the gate. An exemption must identify its exact test,
platform, SHA origin, fingerprint, owner, expiry and evidence. Only temporary
external/platform exclusions are permitted; product bugs and dependency gaps
remain blocking. Run this on the complete platform report set, not a focused
selection that omits baseline tests. A passing focused selection is not release
matrix proof.

Heavy test runs should not depend on one machine's RAM and disk. This directory
holds the two pieces that move them to GitHub's runners for free.

## Why a separate public repository

GitHub Actions bills private repositories against **2 000 free Linux minutes a
month**. This suite shards into 14 jobs; a few full runs exhaust the month, and
overage is charged per minute. Public repositories have **no minute cap at all**.
Self-hosting is not a way out either — since 1 March 2026 self-hosted runners
consume the same quota at list price.

So the code under test is republished to a public mirror, and the repository
people actually develop in stays private.

## What gets published

`mirror_sync.py` republishes the exact source tree with one substitution: the
whole of `.github/workflows/` is replaced by `fs-remote-tests.yml` from this
directory. The upstream project ships ~80 workflows — release publishing,
container image pushes, Discord rotations — that expect credentials the mirror
deliberately does not have. Inheriting them would produce a wall of red runs
and invite someone to add the secrets they ask for.

The mirror commit is built through a scratch git index, so nothing is checked
out and no working tree is touched. Each publish lands on its own ref
(`ci/<branch>/<short-sha>`), so a push is always a create and never overwrites
an earlier run's tree.

## The secret gate

**Anything pushed to a public mirror is public and, in practice, permanent.**

`mirror_sync.py` refuses to publish a tree that trips its scan: known
credential shapes (OpenAI/Anthropic/GitHub/Google/Slack/AWS keys, private key
blocks) and dotenv-style paths.

Pass `--baseline` with a commit that is already public — for this fork, the
public upstream `main`. Only files that diverge from it are scanned. That is
not a shortcut, it is what makes the gate mean anything: the upstream tree is
full of redaction tests, sandbox leak canaries and `.env.example` templates
carrying credential-shaped strings, and a scan that reports those on every run
teaches everyone to pass the override without reading it.

`--i-have-reviewed-the-diff` exists for a genuine false positive. Reach for it
after reading every finding, not to get past the gate.

## One-time setup

1. Create a **new, empty, public** repository — e.g. `familiar-studio-ci`.
   Do not fork the private repository and flip it to public: that would
   publish its history too.
2. Enable Actions on it (new repositories have them on by default).
3. Note its push URL.

The mirror needs no secrets, no environments and no branch protection. It only
ever receives code and runs tests.

## Use

Dry run first — it prints exactly what would be published and stops:

```
python deploy/mirror-ci/mirror_sync.py \
  --mirror-url https://github.com/<you>/familiar-studio-ci.git \
  --baseline <public-upstream-main-sha> \
  --dry-run
```

Then publish the current branch:

```
python deploy/mirror-ci/mirror_sync.py \
  --mirror-url https://github.com/<you>/familiar-studio-ci.git \
  --baseline <public-upstream-main-sha>
```

The push starts the full 14-shard matrix. For a focused run, use the mirror's
**Actions -> FS remote tests -> Run workflow** and fill in `paths`, e.g.
`tests/cloud_execution tests/server/routes/test_cloud_workflows.py`; that skips
the matrix and runs one job.

To get the upstream baseline sha without adding a remote:

```
git fetch --no-tags https://github.com/omnigent-ai/omnigent.git main
git rev-parse FETCH_HEAD
```

## Reading results

Test results land as `junitxml` in each job's uploaded artifact
(`pytest-<group>-<run-id>`), kept for 14 days. `gh run list`, `gh run view` and
`gh run download` against the mirror repository are the scriptable path, which
is why an authenticated `gh` is worth setting up on any machine that needs to
read outcomes rather than look at them.
