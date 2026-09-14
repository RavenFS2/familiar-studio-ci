"""
``harness: trae`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"trae"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Internally instantiates
:class:`omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter` around
a :class:`omnigent.inner.trae_executor.TraeExecutor` configured from env vars
the parent process sets before spawning. Mirrors the pi wrap
(``pi_harness.py``); see that module's docstring for the config-flow
rationale (env vars vs per-request).

Trae Agent contributes no models of its own. Every one of the three values
it needs — model id, base URL, bearer token — arrives on the gateway
transport the parent builds from the agent spec's provider, which is why
this wrap refuses to start an executor without them rather than falling
back to Trae's own ``trae_config.yaml``: a silent fallback would run the
turn against whatever key happens to sit in the operator's home directory
instead of the provider the spec selected.

Env vars read at startup:

- ``HARNESS_TRAE_MODEL``: model identifier as the provider names it, e.g.
  ``"google/gemini-2.5-flash"``. Required.
- ``HARNESS_TRAE_GATEWAY_BASE_URL``: OpenAI-compatible base URL for the
  provider. Required.
- ``HARNESS_TRAE_GATEWAY_AUTH_COMMAND``: shell command printing the bearer
  token for that base URL. Required. The executor runs it once per session
  and writes the result into a per-session config; the token never reaches
  the agent's workspace.
- ``HARNESS_TRAE_CWD``: working directory the agent runs in. ``None`` falls
  back to ``OMNIGENT_RUNNER_WORKSPACE``, then to the inherited cwd.
- ``HARNESS_TRAE_MAX_STEPS``: ceiling on Trae's internal agent steps for one
  turn. ``None`` falls back to
  :data:`~omnigent.inner.trae_executor.DEFAULT_MAX_STEPS`.
- ``OMNIGENT_TRAE_PATH``: absolute path to the ``trae-cli`` binary. ``None``
  searches ``PATH``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI

from omnigent.harness_startup_config import resolve_harness_path
from omnigent.inner.executor import Executor
from omnigent.inner.trae_executor import DEFAULT_MAX_STEPS, TraeExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_logger = logging.getLogger(__name__)

# Env-var keys the wrap reads at executor construction time. See the module
# docstring for semantics; centralized as constants so a misconfiguration is
# a single grep target.
_ENV_MODEL = "HARNESS_TRAE_MODEL"
_ENV_BASE_URL = "HARNESS_TRAE_GATEWAY_BASE_URL"
_ENV_AUTH_COMMAND = "HARNESS_TRAE_GATEWAY_AUTH_COMMAND"
_ENV_CWD = "HARNESS_TRAE_CWD"
_ENV_MAX_STEPS = "HARNESS_TRAE_MAX_STEPS"


def _resolve_max_steps() -> int:
    """Read the per-turn step ceiling, falling back on anything unusable.

    :returns: A positive step ceiling.
    """
    raw = os.environ.get(_ENV_MAX_STEPS, "").strip()
    if not raw:
        return DEFAULT_MAX_STEPS
    try:
        value = int(raw)
    except ValueError:
        _logger.warning("Ignoring non-integer %s=%r", _ENV_MAX_STEPS, raw)
        return DEFAULT_MAX_STEPS
    if value <= 0:
        _logger.warning("Ignoring non-positive %s=%r", _ENV_MAX_STEPS, raw)
        return DEFAULT_MAX_STEPS
    return value


def _build_trae_executor() -> Executor:
    """
    Construct a :class:`TraeExecutor` from env-var config.

    Called lazily by the :class:`ExecutorAdapter` on the first turn, so a
    missing binary or an unresolved provider surfaces as a request-time
    error rather than a FastAPI boot crash.

    :returns: A configured :class:`TraeExecutor`.
    :raises RuntimeError: When the gateway transport is incomplete — the
        model, base URL or bearer-token command is absent.
    """
    model = os.environ.get(_ENV_MODEL, "").strip()
    base_url = os.environ.get(_ENV_BASE_URL, "").strip()
    auth_command = os.environ.get(_ENV_AUTH_COMMAND, "").strip()
    missing = [
        name
        for name, value in (
            (_ENV_MODEL, model),
            (_ENV_BASE_URL, base_url),
            (_ENV_AUTH_COMMAND, auth_command),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "The trae harness runs a model Omnigent resolves, so it cannot start "
            f"without {', '.join(missing)}. Point the agent spec at a provider that "
            "configures an 'openai' family."
        )
    cwd_raw = os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE") or ""
    return TraeExecutor(
        model=model,
        base_url=base_url,
        auth_command=auth_command,
        trae_path=resolve_harness_path("trae"),
        cwd=Path(cwd_raw) if cwd_raw else None,
        max_steps=_resolve_max_steps(),
    )


def create_app() -> FastAPI:
    """
    Build the trae harness's FastAPI app.

    Required entry point per the harness contract — the runner imports this
    module (resolved from
    :data:`omnigent.runtime.harnesses._HARNESS_MODULES`) and invokes
    ``create_app()`` to get the app it serves.

    :returns: The FastAPI app from :class:`ExecutorAdapter`'s ``build``
        method, with the harness API subset wired up.
    """
    adapter = ExecutorAdapter(executor_factory=_build_trae_executor)
    return adapter.build()
