# GitHub Education Capabilities Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a source-configured Copilot coding worker, a root-only read-only GitHub MCP surface, and honest capability-state guidance to the `fs-lead` example bundle.

**Architecture:** Extend the existing Agent Spec v1 bundle rather than adding runtime code: a seventh child agent uses the already implemented `copilot` harness, while a Docker-backed official GitHub MCP declaration is discovered only by the root bundle. Two independent GitHub fences are configured—server-side read-only/lockdown flags and the existing Omnigent `github_policy`—and stable memory/prompt text records entitlement without claiming live availability.

**Tech Stack:** Agent Spec v1 YAML, official GitHub MCP Server `v1.12.1`, existing Omnigent Copilot harness and GitHub policy, Python 3.11+, pytest.

**Spec:** `docs/superpowers/specs/2026-09-15-github-education-capabilities-design.md`

## Global Constraints

- Delivery is source-only: do not build, install, restart, register an agent, mutate the live store/config, merge, push, release, pull the MCP image, or call a provider.
- Keep secrets out of source, prompts, transcripts, argv, URLs, memory, tests, commits, and evidence; only `${GITHUB_PERSONAL_ACCESS_TOKEN}` may appear as an environment reference.
- Copilot Student must use provider auto model selection; `examples/fs-lead/agents/copilot/config.yaml` must not declare `executor.model`.
- The only initial GitHub repository readable through the configured policy is `RavenFS2/familiar-studio-platform`; GitHub writes and destructive operations remain denied.
- The GitHub MCP server belongs only to the root `fs-lead` bundle; Agent Spec v1 child agents do not inherit root MCP tools.
- Capability truth uses exactly `entitled`, `configured`, `live_verified`, and `unavailable`; only the owner-reported `entitled` state dated 2026-09-15 may be recorded in source.
- `configured` and `live_verified` require current installation/runtime evidence and must not be inferred from source files.
- Preserve the existing unrelated machine-sensitive readiness failures for `cursor-native` and `opencode-native`; do not edit them in this work.

---

### Task 1: Register the Copilot coding worker

**Files:**
- Create: `examples/fs-lead/agents/copilot/config.yaml`
- Modify: `examples/fs-lead/config.yaml`
- Modify: `tests/spec/test_fs_lead_example.py`

**Interfaces:**
- Consumes: existing Agent Spec v1 child discovery and `executor.config.harness: copilot` implemented by the runtime.
- Produces: the exact root roster `['claude_code', 'codex', 'agy', 'kiro', 'pi', 'grok', 'copilot']` and a child spec with `executor.model is None`.

- [ ] **Step 1: Write the failing roster and worker-contract tests**

Update the existing exact-roster assertion and add this test to `tests/spec/test_fs_lead_example.py`:

```python
def test_fs_lead_copilot_worker_uses_auto_model_and_peer_guardrails() -> None:
    root = parse(_FS_LEAD_DIR, expand_env=False)
    copilot = parse(_FS_LEAD_DIR / "agents" / "copilot", expand_env=False)
    codex = parse(_FS_LEAD_DIR / "agents" / "codex", expand_env=False)

    assert root.tools.agents == [
        "claude_code", "codex", "agy", "kiro", "pi", "grok", "copilot"
    ]
    assert copilot.executor.type == "omnigent"
    assert copilot.executor.config["harness"] == "copilot"
    assert copilot.executor.model is None
    assert [policy.name for policy in copilot.guardrails.policies] == [
        policy.name for policy in codex.guardrails.policies
    ]
    prompt = " ".join((copilot.instructions or "").split())
    assert all(mode in prompt for mode in ("IMPLEMENT", "REVIEW", "EXPLORE"))
    assert "platform-observed" in prompt
```

- [ ] **Step 2: Run the focused test to verify RED**

Run: `python -m pytest tests/spec/test_fs_lead_example.py -q`

Expected: FAIL because the root roster still has six workers and `examples/fs-lead/agents/copilot/config.yaml` does not exist.

- [ ] **Step 3: Add the minimal Copilot child and roster entry**

Create `examples/fs-lead/agents/copilot/config.yaml` with this contract:

```yaml
spec_version: 1
name: copilot
description: GitHub Copilot coding sub-agent for one bounded IMPLEMENT, REVIEW, or EXPLORE task.
executor:
  type: omnigent
  config:
    harness: copilot
prompt: |
  You are GitHub Copilot, a coding sub-agent dispatched for one bounded task.
  The task prompt names IMPLEMENT, REVIEW, or EXPLORE; do exactly that scope.
  For IMPLEMENT, edit only named files and report exact verification evidence.
  For REVIEW, edit nothing and report findings with file:line evidence.
  For EXPLORE, remain read-only and answer with file:line evidence.
  Do not claim an independent provider family from this worker name. Independent
  review requires current platform-observed provider/model identity proving it
  differs from the producer. Return unavailable when readiness, auth, quota, or
  backend checks fail; never silently substitute a different worker identity.
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
guardrails:
  policies:
    composed_shell:
      type: function
      on: [tool_call]
      function:
        path: omnigent.policies.builtins.composed_shell.composed_command_policy
        arguments:
          risky_action: ASK
    blast_radius:
      type: function
      on: [tool_call]
      function:
        path: omnigent.inner.nessie.policies.blast_radius
        arguments:
          gate_pushes: false
          autonomous_mode: true
```

Copy the complete `trusted_commands` list from the peer `codex` child into the new `blast_radius.arguments` so policy declarations remain equivalent, then append `copilot` to `tools.agents` in `examples/fs-lead/config.yaml`. Do not add a `model` key.

- [ ] **Step 4: Run focused roster and existing Copilot tests to verify GREEN**

Run: `python -m pytest tests/spec/test_fs_lead_example.py tests/onboarding/test_copilot_auth.py tests/onboarding/test_harness_readiness.py -k "fs_lead or copilot" -q`

Expected: PASS; no test may require a real Copilot credential or SDK call.

- [ ] **Step 5: Commit the independently reviewable worker slice**

```powershell
git add examples/fs-lead/config.yaml examples/fs-lead/agents/copilot/config.yaml tests/spec/test_fs_lead_example.py
git commit -m "feat: add Copilot worker to fs-lead"
```

### Task 2: Add the root-only read-only GitHub MCP surface

**Files:**
- Create: `examples/fs-lead/tools/mcp/github.yaml`
- Modify: `examples/fs-lead/config.yaml`
- Create: `tests/spec/test_fs_lead_github_education.py`

**Interfaces:**
- Consumes: bundle discovery for `tools/mcp/*.yaml`, `parse(path, expand_env=False)`, Docker stdio MCP transport, and `omnigent.policies.builtins.github.github_policy`.
- Produces: one root MCP server named `github`, literal env reference `${GITHUB_PERSONAL_ACCESS_TOKEN}`, and `github_guard` policy arguments that restrict reads and deny writes.

- [ ] **Step 1: Write failing structural and effective-policy tests**

Create `tests/spec/test_fs_lead_github_education.py` with repository constants, a helper imported from `tests.policies.builtins.helpers`, and these assertions:

```python
from pathlib import Path

import yaml

from omnigent.policies.builtins.github import github_policy
from omnigent.spec.parser import parse
from tests.policies.builtins.helpers import tool_call_event as tc

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS_LEAD_DIR = _REPO_ROOT / "examples" / "fs-lead"
_ALLOWED_REPO = "RavenFS2/familiar-studio-platform"


def test_fs_lead_github_mcp_is_pinned_root_only_and_read_only() -> None:
    spec = parse(_FS_LEAD_DIR, expand_env=False)
    github = next(server for server in spec.mcp_servers if server.name == "github")

    assert github.transport == "stdio"
    assert github.command == "docker"
    assert github.args == [
        "run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN",
        "-e", "GITHUB_TOOLSETS", "-e", "GITHUB_READ_ONLY",
        "-e", "GITHUB_LOCKDOWN_MODE",
        "ghcr.io/github/github-mcp-server:v1.12.1",
    ]
    assert github.env == {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}",
        "GITHUB_TOOLSETS": "context,repos,issues,pull_requests,actions",
        "GITHUB_READ_ONLY": "1",
        "GITHUB_LOCKDOWN_MODE": "1",
    }
    assert not any((_FS_LEAD_DIR / "agents").glob("*/tools/mcp/github.yaml"))


def test_fs_lead_github_policy_is_allowlisted_and_denies_writes() -> None:
    raw = yaml.safe_load((_FS_LEAD_DIR / "config.yaml").read_text(encoding="utf-8"))
    args = raw["guardrails"]["policies"]["github_guard"]["function"]["arguments"]
    assert args == {
        "read_all": False,
        "read_repos": [_ALLOWED_REPO],
        "write_repos": [],
        "allow_destructive": False,
    }
    policy = github_policy(**args)
    assert policy(tc("mcp__github__get_file_contents", {
        "owner": "RavenFS2", "repo": "familiar-studio-platform"
    })) is None
    assert policy(tc("mcp__github__get_file_contents", {
        "owner": "other", "repo": "private"
    }))["result"] == "DENY"
    assert policy(tc("mcp__github__create_issue", {
        "owner": "RavenFS2", "repo": "familiar-studio-platform"
    }))["result"] == "DENY"
```

- [ ] **Step 2: Run the new tests to verify RED**

Run: `python -m pytest tests/spec/test_fs_lead_github_education.py -q`

Expected: FAIL because the GitHub MCP file and `github_guard` policy do not exist.

- [ ] **Step 3: Add the MCP declaration and policy fence**

Create `examples/fs-lead/tools/mcp/github.yaml`:

```yaml
name: github
transport: stdio
command: docker
args:
  - run
  - -i
  - --rm
  - -e
  - GITHUB_PERSONAL_ACCESS_TOKEN
  - -e
  - GITHUB_TOOLSETS
  - -e
  - GITHUB_READ_ONLY
  - -e
  - GITHUB_LOCKDOWN_MODE
  - ghcr.io/github/github-mcp-server:v1.12.1
env:
  GITHUB_PERSONAL_ACCESS_TOKEN: ${GITHUB_PERSONAL_ACCESS_TOKEN}
  GITHUB_TOOLSETS: context,repos,issues,pull_requests,actions
  GITHUB_READ_ONLY: "1"
  GITHUB_LOCKDOWN_MODE: "1"
```

Add this policy before `coordinator_only` in `examples/fs-lead/config.yaml`:

```yaml
github_guard:
  type: function
  on: [tool_call]
  function:
    path: omnigent.policies.builtins.github.github_policy
    arguments:
      read_all: false
      read_repos: [RavenFS2/familiar-studio-platform]
      write_repos: []
      allow_destructive: false
```

- [ ] **Step 4: Verify MCP parsing and both policy outcomes are GREEN**

Run: `python -m pytest tests/spec/test_fs_lead_github_education.py tests/policies/builtins/test_github.py -q`

Expected: PASS. The parser test uses `expand_env=False`, so it proves the environment reference without resolving or printing a credential.

- [ ] **Step 5: Commit the independently reviewable GitHub-tool slice**

```powershell
git add examples/fs-lead/config.yaml examples/fs-lead/tools/mcp/github.yaml tests/spec/test_fs_lead_github_education.py
git commit -m "feat: add read-only GitHub tools to fs-lead"
```

### Task 3: Record the capability-state contract in prompt and seed memory

**Files:**
- Modify: `examples/fs-lead/config.yaml`
- Modify: `examples/fs-lead/memory/MEMORY.md`
- Modify: `tests/spec/test_fs_lead_github_education.py`

**Interfaces:**
- Consumes: `fs-lead` root prompt and first-run memory seed.
- Produces: identical four-state vocabulary at both surfaces, the owner-reported dated entitlement, and explicit non-live/non-secret boundaries.

- [ ] **Step 1: Add failing state-contract and secret-hygiene tests**

Append to `tests/spec/test_fs_lead_github_education.py`:

```python
def test_fs_lead_capability_state_contract_is_honest() -> None:
    config = (_FS_LEAD_DIR / "config.yaml").read_text(encoding="utf-8")
    memory = (_FS_LEAD_DIR / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    for text in (config, memory):
        for state in ("entitled", "configured", "live_verified", "unavailable"):
            assert state in text
        assert "2026-09-15" in text
        assert "entitled" in text
        assert "source" in text.lower()
        assert "live_verified" in text


def test_github_education_changed_files_contain_no_secret_literal() -> None:
    paths = [
        _FS_LEAD_DIR / "config.yaml",
        _FS_LEAD_DIR / "agents" / "copilot" / "config.yaml",
        _FS_LEAD_DIR / "tools" / "mcp" / "github.yaml",
        _FS_LEAD_DIR / "memory" / "MEMORY.md",
    ]
    joined = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    assert "${GITHUB_PERSONAL_ACCESS_TOKEN}" in joined
    assert "ghp_" not in joined
    assert "github_pat_" not in joined
    assert "Bearer " not in joined
```

- [ ] **Step 2: Run the state tests to verify RED**

Run: `python -m pytest tests/spec/test_fs_lead_github_education.py -q`

Expected: FAIL because the root prompt and memory seed do not yet contain the four-state capability contract.

- [ ] **Step 3: Add concise prompt and memory sections**

Add a `## Внешние возможности и GitHub Education` section to both root prompt and memory seed containing these exact rules:

```text
entitled — владелец/провайдер сообщил о доступе; не использовать.
configured — зависимости и secret reference разрешились; ещё не использовать.
live_verified — текущий минимальный вызов успешен, identity и timestamp наблюдены платформой; использовать только в policy scope.
unavailable — dependency/auth/quota/host/policy/provider check не прошёл; не использовать.
```

Record `2026-09-15: GitHub Education activation owner-reported; state entitled, not configured or live_verified.` State that Copilot requires readiness plus keychain auth, GitHub MCP requires Docker plus `${GITHUB_PERSONAL_ACCESS_TOKEN}`, partner offers are resources rather than agent tools until a consumer and current live check exist, source declarations never prove packaged/live availability, and secret values must never be stored in memory.

- [ ] **Step 4: Run state and hygiene tests to verify GREEN**

Run: `python -m pytest tests/spec/test_fs_lead_github_education.py -q`

Expected: PASS with all four states present at both surfaces and only the permitted environment reference present.

- [ ] **Step 5: Commit the independently reviewable capability-memory slice**

```powershell
git add examples/fs-lead/config.yaml examples/fs-lead/memory/MEMORY.md tests/spec/test_fs_lead_github_education.py
git commit -m "docs: teach fs-lead capability truth states"
```

### Task 4: Verify and prepare the source-only handoff

**Files:**
- Modify: `D:\Raven CLI\LANES.md`
- Modify: `D:\Raven CLI\BUILD-LEDGER.md`
- Create: `D:\Raven CLI\lanes\evidence\FS-GITHUB-EDUCATION-CAPABILITIES-20260915\source-delivery.md`

**Interfaces:**
- Consumes: the three committed source slices and the approved design acceptance list.
- Produces: a clean committed candidate SHA plus coordination evidence that explicitly distinguishes source from package and live runtime.

- [ ] **Step 1: Run focused source acceptance**

Run:

```powershell
python -m pytest tests/spec/test_fs_lead_example.py tests/spec/test_fs_lead_github_education.py tests/spec/test_fs_live_guardrails.py tests/onboarding/test_copilot_auth.py tests/policies/builtins/test_github.py -q
python -m pytest tests/onboarding/test_harness_readiness.py -k copilot -q
python -m ruff check tests/spec/test_fs_lead_example.py tests/spec/test_fs_lead_github_education.py
git diff 9f94e2aa3039f04a3f25c782a3e5b0f9a073cdc6 --check
git status --short --branch
```

Expected: every focused test and Ruff command passes, diff check is silent, and status is clean on `codex/github-education-capabilities-20260915`.

- [ ] **Step 2: Perform exact-artifact review**

Inspect:

```powershell
git diff --stat 9f94e2aa3039f04a3f25c782a3e5b0f9a073cdc6..HEAD
git diff 9f94e2aa3039f04a3f25c782a3e5b0f9a073cdc6..HEAD -- examples/fs-lead tests/spec docs/superpowers
git log --oneline 9f94e2aa3039f04a3f25c782a3e5b0f9a073cdc6..HEAD
```

Expected: only the approved design, plan, worker, root bundle, MCP, memory, and focused tests appear; there are no runtime/store/installed-config changes or secret literals.

- [ ] **Step 3: Write the coordination receipt and delivery rows**

Use `apply_patch` to create `source-delivery.md` and append to `LANES.md` and `BUILD-LEDGER.md`. Record base SHA, candidate SHA, exact changed files, exact commands and exit codes/counts, and these explicit boundaries:

```text
SOURCE: verified in isolated worktree.
PACKAGE: not built or inspected; not proven.
LIVE: not installed, registered, authenticated, or called; not proven.
REMOTE: no push, PR, merge, workflow trigger, or GitHub mutation performed.
```

- [ ] **Step 4: Verify coordination artifacts without mutating product state**

Run:

```powershell
git status --short --branch
git -C "D:\Raven CLI" diff --check -- LANES.md BUILD-LEDGER.md lanes/evidence/FS-GITHUB-EDUCATION-CAPABILITIES-20260915/source-delivery.md
```

Expected: product worktree remains clean; coordination diff check is silent. Do not commit unrelated pre-existing coordination changes.

- [ ] **Step 5: Hand off the clean source candidate**

Report the candidate branch and exact SHA. State that canonical integration and the later package/live gate require separate authority; do not merge or push.
