"""Agent-curated persistent memory — spec-layer data and discovery.

An agent opts in by carrying a ``memory/`` directory next to
``config.yaml`` (its files seed the runtime memory home) or by
declaring a truthy top-level ``memory:`` block. This module holds only
what the spec layer needs: the parsed :class:`MemoryConfig` and
directory discovery. Everything runtime — the stable memory home,
seeding, snapshot rendering, prompt injection, and write locking —
lives in ``omnigent/runtime/agent_memory.py``, and the snapshot enters
the prompt through ``build_instructions``'s framework-instructions
path, never through ``AgentSpec.instructions``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MEMORY_DIR_NAME = "memory"
MEMORY_FILE_NAME = "MEMORY.md"
USER_FILE_NAME = "USER.md"

DEFAULT_MEMORY_MAX_CHARS = 4000
DEFAULT_USER_MAX_CHARS = 2000


@dataclass(frozen=True)
class MemoryConfig:
    """
    Parsed memory settings for one agent.

    Presence of this object on :class:`AgentSpec` means memory is
    enabled; a disabled subsystem is represented by ``None``.

    :param max_chars: Hard cap for ``memory/MEMORY.md``.
    :param user_max_chars: Hard cap for ``memory/USER.md``.
    :param seed_dir: The image's ``memory/`` directory used to seed a
        fresh memory home, or ``None``. Parse-time path into a
        possibly disposable extraction — consumers treat a missing
        seed as an empty start, never an error.
    """

    max_chars: int = DEFAULT_MEMORY_MAX_CHARS
    user_max_chars: int = DEFAULT_USER_MAX_CHARS
    seed_dir: Path | None = None


def discover_memory_dir(root: Path) -> Path | None:
    """
    Return the agent image's ``memory/`` directory when present.

    :param root: The agent image directory containing ``config.yaml``.
    :returns: ``root / "memory"`` when it is a directory, else ``None``.
    """
    memory_dir = root / MEMORY_DIR_NAME
    return memory_dir if memory_dir.is_dir() else None
