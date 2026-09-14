"""Security-contract parity for the polly bundle (``examples/polly``).

``tests/e2e/omnigent/test_example_polly.py`` pins the bundle's SHAPE (which
workers, which harnesses, which skills). This file pins the parts that decide
what a dispatched worker is ALLOWED to do, and pins them *identically across
all seven workers* — the failure mode this suite exists for is one worker
drifting out of the contract while the other six still look right.

Four contracts, each a real incident class:

- **Delivery is mode-gated, never unconditional.** Every worker used to end
  its IMPLEMENT block with "push your task branch and open a PR", so any
  dispatch — including a purely local experiment — ended in a remote write.
  Workers now deliver by an explicit ``DELIVERY_MODE`` and stop when it is
  missing or unrecognized.
- **``gate_pushes`` is on everywhere.** ``gate_pushes: false`` waives the
  approval gate on every outward command (``git push``, ``git fetch``,
  ``gh pr merge``, infra deploy), which is what made an unconditional push
  silent as well as automatic.
- **Review is bound to an immutable full SHA**, and a moved implementer tree
  voids the verdict — otherwise a PASS describes a commit nobody can produce
  again.
- **Nothing polly does lands in the target repository**: worktrees and task
  state live in a state root beside the repo, and every child session is
  bound to its own absolute worktree path.

Pure text/spec inspection — no LLM, no credentials, no server.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

# tests/examples/test_polly_config_parity.py -> repo root is 2 parents up.
_POLLY = Path(__file__).resolve().parents[2] / "examples" / "polly"
_WORKERS = ("agy", "claude_code", "codex", "grok", "kiro", "opencode", "pi")


def _text(path: Path) -> str:
    """Return *path*'s text with runs of whitespace collapsed.

    Every assertion here is about prose hard-wrapped in YAML block scalars and
    Markdown, so a line break must never decide a verdict.

    :param path: File to read, e.g. ``examples/polly/config.yaml``.
    :returns: The file's text with each whitespace run collapsed to one space.
    """
    return " ".join(path.read_text(encoding="utf-8").split())


def _worker_text(name: str) -> str:
    """Return a worker config's whitespace-collapsed text.

    :param name: Worker directory name, e.g. ``"codex"``.
    :returns: Collapsed text of ``agents/<name>/config.yaml``.
    """
    return _text(_POLLY / "agents" / name / "config.yaml")


def _blast_radius_arguments(config: Path) -> dict[str, object]:
    """Return the ``blast_radius`` policy arguments declared in *config*.

    :param config: A polly bundle config, e.g. the orchestrator's.
    :returns: The policy's ``function.arguments`` mapping.
    """
    loaded = yaml.safe_load(config.read_text(encoding="utf-8"))
    policies = loaded.get("guardrails", {}).get("policies", {})
    assert "blast_radius" in policies, f"{config} declares no blast_radius policy"
    arguments = policies["blast_radius"]["function"].get("arguments", {})
    assert isinstance(arguments, dict)
    return arguments


# ── Delivery mode ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("worker", _WORKERS)
def test_worker_never_pushes_or_opens_a_pr_unconditionally(worker: str) -> None:
    """No worker still carries the unconditional push/PR instruction.

    The removed text ("When green, push your task branch and open a PR with
    ``gh pr create``") made a remote write the default ending of every
    IMPLEMENT run, whatever the task actually asked for.

    :param worker: Worker directory name under ``examples/polly/agents``.
    """
    text = _worker_text(worker)
    assert "When green, push your task branch and open a PR" not in text, worker
    # The only IMPERATIVE to open a PR sits under the REMOTE_PR branch. (The
    # phrase also appears as a prohibition under LOCAL_INTEGRATION, which is
    # why this asserts on the instruction, not on any mention.)
    instruction = "push your task branch and open a PR with `gh pr create`"
    assert text.count(instruction) == 1, worker
    assert text.index(instruction) > text.index("DELIVERY_MODE: REMOTE_PR"), worker


@pytest.mark.parametrize("worker", _WORKERS)
def test_worker_declares_both_delivery_modes(worker: str) -> None:
    """Each worker spells out LOCAL_INTEGRATION and REMOTE_PR and what each means.

    :param worker: Worker directory name under ``examples/polly/agents``.
    """
    text = _worker_text(worker)
    assert "DELIVERY_MODE: LOCAL_INTEGRATION" in text, worker
    assert "DELIVERY_MODE: REMOTE_PR" in text, worker
    # LOCAL_INTEGRATION is commit-and-stop: no remote write at all.
    assert "commit inside your own worktree and STOP there" in text, worker
    assert "Do NOT run `git push`, `gh pr create`" in text, worker
    # Either mode reports a full, unabbreviated SHA.
    assert "full 40-hex commit SHA" in text, worker
    assert "never force-push" in text, worker


@pytest.mark.parametrize("worker", _WORKERS)
def test_worker_stops_on_missing_or_unknown_delivery_mode(worker: str) -> None:
    """A missing, duplicated, or unrecognized mode halts the worker.

    Fail-stop, not fail-open: the worker must not commit, push, or open a PR
    while guessing what the orchestrator meant, and must never fall back to
    the remote path.

    :param worker: Worker directory name under ``examples/polly/agents``.
    """
    text = _worker_text(worker)
    assert (
        "If that line is missing, appears more than once, or names anything "
        "other than those two exact values, the dispatch is INVALID"
    ) in text, worker
    assert "do no work, make no commit, push nothing, open no PR" in text, worker
    assert "BLOCKED: invalid DELIVERY_MODE" in text, worker
    assert "never fall back to REMOTE_PR" in text, worker


@pytest.mark.parametrize("worker", _WORKERS)
def test_worker_stays_inside_its_own_worktree(worker: str) -> None:
    """No worker may write in the orchestrator's checkout or the target repo.

    :param worker: Worker directory name under ``examples/polly/agents``.
    """
    text = _worker_text(worker)
    assert (
        "Never write, commit, or push in the orchestrator's checkout or another worker's worktree"
    ) in text, worker
    assert (
        "never create git worktrees or drop scratch/state files inside the target repository"
    ) in text, worker


def test_orchestrator_declares_the_delivery_mode_contract() -> None:
    """polly must stamp exactly one mode on every implement dispatch."""
    config = _text(_POLLY / "config.yaml")

    assert "DELIVERY MODES" in config
    assert (
        "Every `implement` dispatch's `args.input` MUST carry exactly one "
        "line of the form `DELIVERY_MODE: <MODE>`"
    ) in config
    # LOCAL_INTEGRATION is the default; REMOTE_PR is opt-in per human request.
    assert "This is the DEFAULT: use it unless the human asked for a remote deliverable" in config
    assert "Choose it only when the human asked for a PR or a pushed branch" in config
    # Ambiguity goes to the human, never to a guess.
    assert "do not guess, and do not default to `REMOTE_PR`" in config
    # Read-only purposes carry no mode at all.
    assert "`review`, `explore`, and `search` dispatches carry no delivery mode" in config


def test_fanout_stamps_the_delivery_mode_on_every_dispatch() -> None:
    """The fan-out workflow cannot dispatch an unlabelled implement task."""
    fanout = _text(_POLLY / "skills" / "fanout" / "SKILL.md")

    assert "DELIVERY_MODE: LOCAL_INTEGRATION" in fanout
    assert "DELIVERY_MODE: REMOTE_PR" in fanout
    assert "never omit it and never guess" in fanout
    # The PR step is conditional on the mode, not the tail of every run.
    assert "Only in `REMOTE_PR`" in fanout
    assert "In `LOCAL_INTEGRATION` the commit SHA is the deliverable" in fanout


def test_delivery_contract_is_identical_across_all_seven_workers() -> None:
    """The delivery block is identical in every worker config.

    Seven copies of one contract drift silently: one worker keeps pushing
    after the other six stopped, and a shape test still passes. Parity is
    asserted on the extracted block, so a reworded copy fails here rather
    than in production.
    """
    opening = "- Deliver by the dispatch's DELIVERY MODE"
    closing = "unchanged by your run."
    blocks: dict[str, str] = {}
    for worker in _WORKERS:
        # Collapsed first: ``kiro`` orders IMPLEMENT after REVIEW and wraps
        # its lines differently, so neither line breaks nor the surrounding
        # section order may affect what is compared.
        text = _worker_text(worker)
        start = text.index(opening)
        end = text.index(closing, start) + len(closing)
        blocks[worker] = text[start:end]
    reference = blocks["codex"]
    drifted = sorted(name for name, block in blocks.items() if block != reference)
    assert drifted == [], f"workers disagree on the delivery contract: {drifted}"


# ── Push gating ──────────────────────────────────────────────────────────────


def test_no_config_in_the_bundle_waives_the_push_gate() -> None:
    """``gate_pushes: false`` appears nowhere in the bundle."""
    offenders = [
        path.relative_to(_POLLY).as_posix()
        for path in sorted(_POLLY.rglob("*.yaml"))
        if "gate_pushes: false" in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"push gate waived in: {offenders}"


@pytest.mark.parametrize(
    "config",
    ["config.yaml", *(f"agents/{worker}/config.yaml" for worker in _WORKERS)],
)
def test_blast_radius_gates_pushes(config: str) -> None:
    """Every ``blast_radius`` in the bundle gates outward commands.

    :param config: Bundle-relative config path.
    """
    arguments = _blast_radius_arguments(_POLLY / config)
    assert arguments.get("gate_pushes") is True, config


# ── Immutable-SHA review ─────────────────────────────────────────────────────


def test_review_is_pinned_to_a_full_immutable_sha() -> None:
    """Review reads a resolved 40-hex SHA pair, never a moving ref."""
    config = _text(_POLLY / "config.yaml")
    cross_review = _text(_POLLY / "skills" / "cross-review" / "SKILL.md")

    for text in (config, cross_review):
        assert "REVIEW IS BOUND TO AN IMMUTABLE SHA" in text
        assert "git -C <worktree> rev-parse HEAD" in text
        assert "never an abbreviated SHA" in text
        assert "git -C <worktree> diff <base_sha> <head_sha>" in text
        # An unreviewable dirty tree is caught before a reviewer is paid for.
        assert "git -C <worktree> status --porcelain` empty" in text

    # The old moving-target instructions are gone.
    assert "gh pr diff <pr>" not in cross_review
    assert "diff main...HEAD" not in cross_review


def test_a_moved_implementer_tree_voids_the_review() -> None:
    """A verdict is valid only for the exact SHA it was issued against."""
    config = _text(_POLLY / "config.yaml")
    cross_review = _text(_POLLY / "skills" / "cross-review" / "SKILL.md")

    for text in (config, cross_review):
        assert "re-read `git -C <worktree> rev-parse HEAD`" in text
        assert "the review is VOID" in text
        assert "A PASS is valid ONLY for the exact SHA it was issued against" in text


# ── Repository hygiene and workspace binding ─────────────────────────────────


def test_worktrees_and_task_state_live_outside_the_target_repository() -> None:
    """The state root is a sibling of the repo, never a directory inside it."""
    config = _text(_POLLY / "config.yaml")
    fanout = _text(_POLLY / "skills" / "fanout" / "SKILL.md")

    assert "KEEP THE TARGET REPOSITORY CLEAN" in config
    for text in (config, fanout):
        assert "../.polly/<repo>/worktrees/<task_id>" in text
        assert "../.polly/<repo>/registry.json" in text
    assert (
        "Never create `.worktrees/`, `.polly/`, scratch files, or task state "
        "inside the repository itself"
    ) in config
    assert "never rely on adding them to `.gitignore`" in config
    # Cleanup leaves no administrative residue either.
    assert "git worktree prune" in config

    # No in-repo path survives anywhere in the bundle.
    for path in sorted(_POLLY.rglob("*")):
        if not path.is_file():
            continue
        body = path.read_text(encoding="utf-8")
        assert ".worktrees/<task_id>" not in body, path
        assert "`.polly/registry.json`" not in body, path


def test_every_child_session_is_bound_to_its_own_absolute_worktree() -> None:
    """A creating dispatch must pass ``args.workspace`` as an absolute path."""
    config = _text(_POLLY / "config.yaml")
    fanout = _text(_POLLY / "skills" / "fanout" / "SKILL.md")

    assert "BIND EVERY CHILD TO ITS OWN WORKTREE" in config
    assert "MUST pass `args.workspace` — the ABSOLUTE path of that worker's worktree" in config
    assert (
        "Relative paths, `~`, and a path that is not an existing directory "
        "are rejected at dispatch"
    ) in config
    assert "Continuation sends to an existing title must NOT repeat `workspace`" in config
    assert 'workspace: "<absolute worktree path>"' in fanout
