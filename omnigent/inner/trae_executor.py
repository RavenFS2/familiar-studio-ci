"""
Executor driving ByteDance's Trae Agent (``trae-cli``) as an Omnigent harness.

FS-TRAE-HARNESS-01. Trae Agent is not a new source of models: it is a
different *executor* placed over a model Omnigent already resolves. The
harness therefore takes the gateway transport every Omnigent-credentialed
harness takes (model + base URL + a command that prints the bearer token)
and writes it into a per-session ``trae_config.yaml``. Whichever provider
the agent spec selects — any of the configured ``providers:`` entries that
expose an ``openai`` family — is the provider Trae talks to. Trae itself
is told only "provider: openai, here is a base URL and a key".

Each turn spawns one ``trae-cli run`` and ends when it exits: Trae has no
resume, no session id and no stdio protocol, so a turn is a whole process.
Tools are Trae's own (``bash``, ``str_replace_based_edit_tool``,
``sequentialthinking``, ``task_done``) and run inside its loop — this is
the point of the harness, and it means Trae's own tool calls do not pass
Omnigent's TOOL_CALL policy, exactly as with the ``goose`` and ``qwen``
rows. Omnigent's builtin tools can still be added over MCP; Trae's native
file and shell tools stay its own.

Four facts about ``trae-cli`` were established by live runs on
2026-09-11 and are encoded here rather than rediscovered:

- **Its dependency set is incomplete.** ``docker`` and ``pexpect`` are
  imported unconditionally by ``trae_agent.agent.base_agent`` but are not
  installed by a plain ``uv tool install``. The install spec passes both
  with ``--with``.
- **Its model config has no defaults.** ``ModelConfig`` requires
  ``top_p``, ``top_k``, ``parallel_tool_calls`` and ``max_retries`` to be
  present, so :func:`build_trae_config` writes all of them.
- **It is POSIX-only in practice.** Its ``bash`` tool decodes the child
  process's output as UTF-8; on Windows ``cmd.exe`` emits the OEM code
  page and every single tool call fails with ``'utf-8' codec can't decode
  byte 0x8a``. A Windows run therefore burns its whole step budget and
  returns ``success: false``. The readiness gate refuses Windows for this
  reason; the harness belongs on a Linux host (the WSL host that already
  carries ``kiro`` and ``opencode``).
- **Its console writes emoji.** Under a non-UTF-8 Windows console even
  the summary panel raises ``UnicodeEncodeError``, so the spawn env pins
  ``PYTHONUTF8`` / ``PYTHONIOENCODING`` regardless of platform.

Not every provider suits it. Trae declares fairly loose tool schemas, and
a gateway that validates them strictly rejects the call rather than the
arguments: on 2026-09-11 Groq (``openai/gpt-oss-120b``) refused every
attempt with ``tool_use_failed``, while OpenRouter
(``google/gemini-2.5-flash``) completed the same task in three steps. The
harness cannot detect this ahead of time, so a provider refusal is
surfaced verbatim instead of being retried.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import yaml

from omnigent.inner.datamodel import Message
from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorUsage,
    TextChunk,
    ToolSpec,
    TurnComplete,
)

_logger = logging.getLogger(__name__)

#: The model entry name written into the generated config. Trae resolves
#: ``agents.trae_agent.model`` against ``models:``; the name is internal to
#: the generated file and never reaches the provider.
_MODEL_ENTRY = "omnigent_model"

#: The provider entry name written into the generated config. Always
#: ``openai`` — the harness only ever hands Trae an OpenAI-compatible base
#: URL, whatever vendor is actually behind it.
_PROVIDER_ENTRY = "openai"

#: Trae's own tool set, pinned so a vendor default change cannot silently
#: alter what the agent can do. ``task_done`` is how Trae ends a run.
DEFAULT_TRAE_TOOLS: tuple[str, ...] = (
    "bash",
    "str_replace_based_edit_tool",
    "sequentialthinking",
    "task_done",
)

#: Default ceiling on Trae's internal agent steps for one turn.
DEFAULT_MAX_STEPS = 30

#: Seconds to wait for the bearer-token command before giving up.
_AUTH_COMMAND_TIMEOUT_S = 30.0


def _extract_last_user_text(messages: Sequence[Message]) -> str:
    """Return the newest user message's text.

    :param messages: Conversation history handed to the executor.
    :returns: The text of the last user message, or ``""`` when there is
        none (a turn with nothing to answer).
    """
    for message in reversed(list(messages)):
        if getattr(message, "role", None) != "user":
            continue
        content = getattr(message, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") in ("text", "input_text")
            ]
            joined = "\n".join(part for part in parts if part)
            if joined:
                return joined
    return ""


def build_trae_config(
    *,
    model: str,
    base_url: str,
    api_key: str,
    max_steps: int = DEFAULT_MAX_STEPS,
    tools: Sequence[str] = DEFAULT_TRAE_TOOLS,
    max_tokens: int = 4096,
    temperature: float = 0.5,
) -> dict[str, Any]:
    """Build the ``trae_config.yaml`` body for one session.

    Every ``ModelConfig`` field is written explicitly: the vendor's
    dataclass declares no defaults, so a config missing ``top_p``,
    ``top_k``, ``parallel_tool_calls`` or ``max_retries`` fails at startup
    with a ``TypeError`` about missing positional arguments rather than a
    readable config error.

    Lakeview (Trae's second-model summarizer) is disabled: it would issue
    extra calls against the same provider for prettier console output that
    nothing in Omnigent reads.

    :param model: Model id as the provider names it, e.g.
        ``"google/gemini-2.5-flash"``.
    :param base_url: OpenAI-compatible base URL for the provider.
    :param api_key: Bearer token for that base URL.
    :param max_steps: Ceiling on Trae's internal agent steps.
    :param tools: Trae's own tool names to enable.
    :param max_tokens: Upper bound on generated tokens per model response.
    :param temperature: Sampling temperature.
    :returns: A JSON/YAML-shaped mapping ready to be written.
    """
    return {
        "agents": {
            "trae_agent": {
                "enable_lakeview": False,
                "model": _MODEL_ENTRY,
                "max_steps": max_steps,
                "tools": list(tools),
            }
        },
        "model_providers": {
            _PROVIDER_ENTRY: {
                "provider": "openai",
                "api_key": api_key,
                "base_url": base_url,
            }
        },
        "models": {
            _MODEL_ENTRY: {
                "model_provider": _PROVIDER_ENTRY,
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "top_p": 1.0,
                "top_k": 0,
                "parallel_tool_calls": True,
                "max_retries": 3,
            }
        },
    }


def write_trae_config(directory: Path, config: dict[str, Any]) -> Path:
    """Write *config* to ``trae_config.yaml`` under *directory*, owner-only.

    The file carries a real bearer token, so it is created with ``0600``
    before anything is written into it and lives in a per-session
    directory rather than the agent's workspace — a workspace file would
    be visible to the very agent the token is meant to be hidden from, and
    could be committed by it.

    :param directory: Per-session directory to write into.
    :param config: The config body from :func:`build_trae_config`.
    :returns: Path to the written file.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "trae_config.yaml"
    # Create empty and restrict before the secret lands in it.
    path.touch(mode=0o600, exist_ok=True)
    try:
        os.chmod(path, 0o600)
    except OSError as exc:  # pragma: no cover - platform dependent
        _logger.debug("Could not restrict %s: %s", path, exc)
    path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def build_trae_args(
    *,
    trae_path: str,
    task: str,
    config_file: Path,
    working_dir: Path | None,
    trajectory_file: Path,
    max_steps: int,
) -> list[str]:
    """Build the ``trae-cli run`` argv for one turn.

    ``--console-type simple`` keeps the output line-oriented; the ``rich``
    console redraws panels, which streams as cursor control sequences
    rather than text.

    :param trae_path: Path to the ``trae-cli`` binary.
    :param task: The composed task text.
    :param config_file: Generated config for this session.
    :param working_dir: Directory Trae runs the task in, or ``None`` to
        inherit the executor's cwd.
    :param trajectory_file: Where Trae writes its JSON trajectory.
    :param max_steps: Ceiling on Trae's internal agent steps.
    :returns: The argv list.
    """
    args = [
        trae_path,
        "run",
        task,
        "--config-file",
        str(config_file),
        "--console-type",
        "simple",
        "--trajectory-file",
        str(trajectory_file),
        "--max-steps",
        str(max_steps),
    ]
    if working_dir is not None:
        args += ["--working-dir", str(working_dir)]
    return args


def summarize_trajectory(path: Path) -> tuple[str | None, ExecutorUsage | None, bool]:
    """Read a Trae trajectory and reduce it to what one turn reports.

    Trae's own ``final_result`` is frequently empty: a run that ends by
    calling ``task_done`` leaves every ``llm_response.content`` blank, so
    taking the vendor's final text verbatim would report nothing for a
    turn that did real work. The newest non-empty assistant content wins;
    failing that the vendor's ``final_result``; failing that a synthesized
    line naming the outcome and the step count, because "the agent edited
    your files and said nothing" is not a useful turn.

    Usage is summed across ``llm_interactions``, whose keys already match
    :data:`~omnigent.inner.executor.ExecutorUsage` exactly.

    :param path: The ``--trajectory-file`` Trae was told to write.
    :returns: ``(response, usage, success)``. ``response`` is ``None`` only
        when the file is unreadable; ``success`` is Trae's own verdict.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _logger.warning("Unreadable Trae trajectory at %s: %s", path, exc)
        return None, None, False
    if not isinstance(raw, dict):
        return None, None, False

    steps = raw.get("agent_steps") if isinstance(raw.get("agent_steps"), list) else []
    response: str | None = None
    for step in reversed(steps):
        if not isinstance(step, dict):
            continue
        llm_response = step.get("llm_response")
        content = llm_response.get("content") if isinstance(llm_response, dict) else None
        if isinstance(content, str) and content.strip():
            response = content.strip()
            break
    if response is None:
        final = raw.get("final_result")
        response = final.strip() if isinstance(final, str) and final.strip() else None

    success = bool(raw.get("success"))
    if response is None:
        outcome = "completed" if success else "did not complete"
        response = f"Trae Agent {outcome} the task in {len(steps)} step(s) without a text reply."

    usage = _sum_usage(raw.get("llm_interactions"))
    return response, usage, success


def _sum_usage(interactions: object) -> ExecutorUsage | None:
    """Sum per-interaction token usage into one turn total.

    :param interactions: The trajectory's ``llm_interactions`` value.
    :returns: Summed usage, or ``None`` when nothing reported any.
    """
    if not isinstance(interactions, list):
        return None
    totals: dict[str, int] = {}
    for interaction in interactions:
        if not isinstance(interaction, dict):
            continue
        response = interaction.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
    if not totals:
        return None
    if "input_tokens" in totals or "output_tokens" in totals:
        totals["total_tokens"] = totals.get("input_tokens", 0) + totals.get("output_tokens", 0)
    return totals


class TraeExecutor(Executor):
    """Run one ``trae-cli`` process per turn over an Omnigent-resolved model.

    :param model: Model id to pin, as the provider names it.
    :param base_url: OpenAI-compatible base URL for the provider.
    :param auth_command: Shell command printing the bearer token. This is
        the gateway transport every Omnigent-credentialed harness receives;
        it is executed per session, not per turn.
    :param trae_path: Path to ``trae-cli``, or ``None`` to search ``PATH``.
    :param cwd: Working directory for the agent, or ``None`` to inherit.
    :param max_steps: Ceiling on Trae's internal agent steps per turn.
    :param state_dir: Directory for generated config and trajectories, or
        ``None`` for a private temp directory.
    """

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        auth_command: str,
        trae_path: str | None = None,
        cwd: Path | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        state_dir: Path | None = None,
    ) -> None:
        self._model = model
        self._base_url = base_url
        self._auth_command = auth_command
        self._trae_path = trae_path or shutil.which("trae-cli") or "trae-cli"
        self._cwd = cwd
        self._max_steps = max_steps
        self._owned_temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if state_dir is None:
            self._owned_temp_dir = tempfile.TemporaryDirectory(prefix="omnigent-trae-")
            state_dir = Path(self._owned_temp_dir.name)
        self._state_dir = state_dir
        self._config_path: Path | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._turn_index = 0

    def supports_streaming(self) -> bool:
        """Return ``True`` — Trae's simple console is line-oriented output."""
        return True

    def handles_tools_internally(self) -> bool:
        """Return ``True`` — Trae runs its own tool loop.

        Trae owns ``bash`` and its edit tool and never surfaces a tool call
        for Omnigent to dispatch. As with ``goose`` and ``qwen``, those
        native calls therefore do not pass Omnigent's TOOL_CALL policy.
        """
        return True

    def _resolve_api_key(self) -> str:
        """Run the bearer-token command and return its output.

        :returns: The token, stripped.
        :raises RuntimeError: When the command fails or prints nothing.
        """
        try:
            completed = subprocess.run(
                self._auth_command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=_AUTH_COMMAND_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"Trae bearer-token command failed: {exc}") from exc
        token = (completed.stdout or "").strip()
        if completed.returncode != 0 or not token:
            raise RuntimeError(
                "Trae bearer-token command produced no token "
                f"(exit {completed.returncode}); stderr: {(completed.stderr or '').strip()[:200]}"
            )
        return token

    def _ensure_config(self) -> Path:
        """Write the session config once and reuse it for later turns.

        :returns: Path to the generated ``trae_config.yaml``.
        """
        if self._config_path is not None and self._config_path.is_file():
            return self._config_path
        config = build_trae_config(
            model=self._model,
            base_url=self._base_url,
            api_key=self._resolve_api_key(),
            max_steps=self._max_steps,
        )
        self._config_path = write_trae_config(self._state_dir, config)
        return self._config_path

    def _spawn_env(self) -> dict[str, str]:
        """Return the child environment, with UTF-8 I/O forced.

        Trae's console prints emoji in its summary panel. On a console
        whose encoding is not UTF-8 that raises ``UnicodeEncodeError`` and
        takes the whole run down after the work is already done, so the
        encoding is pinned rather than left to the platform default.

        :returns: The environment mapping for the child process.
        """
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn by spawning ``trae-cli run``.

        Trae has no resume and no session id, so the instructions are
        composed into the task text on every turn rather than delivered
        once.

        :param messages: Conversation history from Omnigent.
        :param tools: Omnigent tool schemas; unused, Trae uses its own.
        :param system_prompt: Composed instructions, prefixed to the task.
        :param config: Per-turn overrides (model).
        :yields: ``TextChunk`` for each output line, then ``TurnComplete``;
            ``ExecutorError`` when the process cannot run or Trae reports
            the task unfinished.
        """
        del tools  # Trae executes its own tools; Omnigent's schemas do not apply.
        user_text = _extract_last_user_text(messages)
        if not user_text:
            yield TurnComplete(response=None)
            return
        if config is not None and config.model:
            self._model = config.model
            self._config_path = None  # Re-write the config for the new model.

        task = f"{system_prompt}\n\n{user_text}" if system_prompt else user_text
        try:
            config_file = self._ensure_config()
        except RuntimeError as exc:
            yield ExecutorError(message=str(exc), retryable=False)
            return

        self._turn_index += 1
        trajectory = self._state_dir / f"trajectory_{self._turn_index}.json"
        args = build_trae_args(
            trae_path=self._trae_path,
            task=task,
            config_file=config_file,
            working_dir=self._cwd,
            trajectory_file=trajectory,
            max_steps=self._max_steps,
        )

        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(self._cwd) if self._cwd else None,
                env=self._spawn_env(),
            )
        except (OSError, ValueError) as exc:
            yield ExecutorError(message=f"Could not start trae-cli: {exc}", retryable=False)
            return

        self._process = process
        try:
            assert process.stdout is not None
            async for raw_line in process.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    yield TextChunk(text=line + "\n")
            await process.wait()
        finally:
            self._process = None

        response, usage, success = summarize_trajectory(trajectory)
        if response is None:
            yield ExecutorError(
                message=(
                    f"trae-cli exited {process.returncode} and wrote no readable trajectory; "
                    "see the streamed output above for the cause."
                ),
                retryable=False,
                usage=usage,
            )
            return
        if not success:
            # Trae's own verdict, not the exit code: it exits 0 on a task it
            # could not finish. Retryable — a step-budget exhaustion or a
            # provider hiccup often clears on a second attempt, while a
            # schema-incompatible provider will fail the same way and say so.
            yield ExecutorError(message=response, retryable=True, usage=usage)
            return
        yield TurnComplete(response=response, usage=usage)

    async def interrupt_session(self, session_key: str) -> bool:
        """Terminate the running ``trae-cli`` process, if any.

        :param session_key: Omnigent session key; unused, this executor
            runs at most one process at a time.
        :returns: ``True`` when a process was signalled.
        """
        del session_key
        process = self._process
        if process is None or process.returncode is not None:
            return False
        process.terminate()
        return True

    async def close(self) -> None:
        """Terminate any live process and drop the generated config."""
        process = self._process
        if process is not None and process.returncode is None:
            process.terminate()
        if self._owned_temp_dir is not None:
            self._owned_temp_dir.cleanup()
            self._owned_temp_dir = None
