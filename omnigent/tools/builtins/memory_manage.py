"""Built-in tool: curate the agent's persistent memory files.

The write half of the agent-curated memory loop; the read half
(snapshot rendering and prompt injection) lives in
``omnigent/runtime/agent_memory.py``. Registered by
``ToolManager._register_memory_tools`` (and dispatched by the runner's
memory branch) against the agent's stable memory home — never via
``tools.builtins``.

Contract highlights:

- writes persist immediately via a locked read-modify-write and an
  fsynced atomic replace; the prompt snapshot updates at the next
  session, and the tool says so;
- caps are hard: an over-cap result is rejected with current usage —
  except mutations that shrink the file, so an externally over-filled
  memory can always be recovered incrementally;
- reads are strict UTF-8: a non-UTF-8 file yields an error instead of
  silently mojibake-ing the whole memory on write-back;
- a mutation may not INTRODUCE a section-delimiter line (six-plus
  ``=``, Unicode-aware, checked on the whole resulting file) — the
  mechanical half of the prompt-injection defense; rendering also
  neutralizes any that exist.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from omnigent.spec.memory import (
    MEMORY_FILE_NAME,
    USER_FILE_NAME,
    MemoryConfig,
)
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import parse_json_object_arguments

_TARGET_FILES = {
    "memory": MEMORY_FILE_NAME,
    "user": USER_FILE_NAME,
}

_DELIMITER_ERROR = (
    "the resulting file would contain a line starting with '======' "
    "(reserved for memory section delimiters) — rephrase the entry"
)


def _memory_hygiene_notice(content: str, cap: int) -> str:
    """Report curation findings after persistence, without echoing memory."""
    try:
        from omnigent.orchestration.memory_hygiene import audit_memory_text

        report = audit_memory_text(content, cap=cap)
        if not report.reason_codes:
            return "Memory hygiene: ALLOW."
        return (
            f"Memory hygiene: {report.outcome} ({', '.join(report.reason_codes)}). "
            "Advisory only; consider consolidating or dating entries. "
            "The saved content was not changed by this check."
        )
    except Exception:
        # Persistence has succeeded; even a broken/missing auditor must not
        # turn that into a failed write or leak text via an exception.
        return "Memory hygiene: unavailable; the write is still persisted."


class MemoryManageTool(Tool):
    """
    Add, replace, or remove entries in the agent's persistent memory.

    :param memory_dir: The agent's stable memory home (resolved by
        ``omnigent.runtime.agent_memory.ensure_memory_home``).
    :param config: Caps for the two memory files.
    """

    def __init__(self, memory_dir: Path, config: MemoryConfig) -> None:
        self._memory_dir = memory_dir
        self._config = config

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"memory_manage"``.
        """
        return "memory_manage"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Curate your persistent memory (MEMORY.md) and user profile "
            "(USER.md). Use it to save durable facts, lessons learned, "
            "project conventions, and user preferences so future sessions "
            "start with them. Actions: add (append an entry), replace (swap "
            "old_text for new_text), remove (delete old_text). Changes "
            "persist to disk immediately and appear in the system prompt "
            "from the next session. Each file has a hard character cap — "
            "consolidate before adding when near the cap."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: A tool schema dict.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "replace", "remove"],
                            "description": "The mutation to perform.",
                        },
                        "target": {
                            "type": "string",
                            "enum": ["memory", "user"],
                            "description": (
                                "Which file to edit: 'memory' (MEMORY.md, agent "
                                "facts/lessons — the default) or 'user' (USER.md, "
                                "user identity/preferences)."
                            ),
                        },
                        "text": {
                            "type": "string",
                            "description": (
                                "For action=add: the entry to append. Keep it a "
                                "short, self-contained fact."
                            ),
                        },
                        "old_text": {
                            "type": "string",
                            "description": (
                                "For replace/remove: exact existing text to swap out or delete."
                            ),
                        },
                        "new_text": {
                            "type": "string",
                            "description": "For action=replace: the replacement text.",
                        },
                    },
                    "required": ["action"],
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Apply one memory mutation under the cross-process file lock.

        :param arguments: JSON arguments from the LLM.
        :param ctx: Execution context (unused — the home directory is
            fixed at construction).
        :returns: A confirmation with the file's new usage, or an
            ``ERROR: ...`` string.
        """
        del ctx
        from omnigent.runtime.agent_memory import memory_file_lock

        parsed, error = parse_json_object_arguments(arguments)
        if error is not None or parsed is None:
            return f"ERROR: {error}"

        action = parsed.get("action")
        if action not in ("add", "replace", "remove"):
            return "ERROR: action must be one of: add, replace, remove"
        target = parsed.get("target", "memory")
        if target not in _TARGET_FILES:
            return "ERROR: target must be 'memory' or 'user'"

        cap = self._config.max_chars if target == "memory" else self._config.user_max_chars
        path = self._memory_dir / _TARGET_FILES[target]

        try:
            with memory_file_lock(self._memory_dir):
                return self._mutate_locked(action, path, cap, parsed)
        except TimeoutError:
            return (
                f"ERROR: {path.name} is busy (another session is writing memory "
                "right now) — retry in a moment."
            )

    def _mutate_locked(self, action: str, path: Path, cap: int, parsed: dict[str, Any]) -> str:
        """
        Read-modify-write one file; caller holds the memory lock.

        :param action: Validated action name.
        :param path: Target memory file.
        :param cap: Cap for this file.
        :param parsed: Parsed tool arguments.
        :returns: Result string for the LLM.
        """
        current = ""
        if path.exists():
            try:
                current = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                return (
                    f"ERROR: {path.name} is not valid UTF-8 (probably hand-edited "
                    "and saved in a legacy encoding). Refusing to touch it so the "
                    "content is not corrupted — re-save the file as UTF-8 first."
                )
            except OSError as exc:
                return f"ERROR: cannot read {path.name}: {exc}"

        updated, error = self._apply(action, current, parsed)
        if error is not None or updated is None:
            return f"ERROR: {error}"

        # Injection barrier on the RESULT (catches delimiter runs assembled
        # by remove/replace, Unicode-hidden ones included). A file that
        # already carries delimiters stays editable — rendering neutralizes
        # them — but a mutation may not introduce the first one.
        from omnigent.runtime.agent_memory import contains_delimiter_line

        if contains_delimiter_line(updated) and not contains_delimiter_line(current):
            return f"ERROR: {_DELIMITER_ERROR}"

        # Hard cap — but always allow mutations that shrink the file, so an
        # externally over-filled memory can be recovered incrementally.
        if len(updated) > cap and len(updated) >= len(current):
            return (
                f"ERROR: {path.name} would grow to {len(updated)}/{cap} chars. "
                "The cap is a hard limit — remove or consolidate existing "
                "entries first (action=remove / action=replace), then retry."
            )

        try:
            self._write_atomic(path, updated)
        except OSError as exc:
            return f"ERROR: cannot write {path.name}: {exc}"

        pct = round(len(updated) * 100 / cap) if cap else 100
        over = " (still over cap — keep consolidating)" if len(updated) > cap else ""
        return (
            f"OK: {path.name} updated — {len(updated)}/{cap} chars ({pct}%){over}. "
            "Persisted to disk now; visible in the system prompt from the "
            f"next session.\n{_memory_hygiene_notice(updated, cap)}"
        )

    @staticmethod
    def _apply(action: str, current: str, parsed: dict[str, Any]) -> tuple[str | None, str | None]:
        """
        Compute the mutated file content.

        :param action: ``add`` / ``replace`` / ``remove``.
        :param current: Current file content (may be empty).
        :param parsed: Parsed tool arguments.
        :returns: ``(updated_content, None)`` on success or
            ``(None, error_message)`` on a usage error.
        """
        if action == "add":
            text = parsed.get("text")
            if not isinstance(text, str) or not text.strip():
                return None, "action=add requires non-empty 'text'"
            entry = text.strip()
            base = current.rstrip()
            return (f"{base}\n\n{entry}\n" if base else f"{entry}\n"), None

        old_text = parsed.get("old_text")
        if not isinstance(old_text, str) or not old_text:
            return None, f"action={action} requires 'old_text'"
        if old_text not in current:
            return None, (
                "old_text not found in the file — pass the exact existing "
                "text (check the memory snapshot in your system prompt)"
            )

        if action == "replace":
            new_text = parsed.get("new_text")
            if not isinstance(new_text, str) or not new_text.strip():
                return None, "action=replace requires non-empty 'new_text'"
            updated = current.replace(old_text, new_text.strip(), 1)
        else:  # remove
            updated = current.replace(old_text, "", 1)

        # Collapse the whitespace holes a removal/replacement leaves so
        # entries stay blank-line separated.
        while "\n\n\n" in updated:
            updated = updated.replace("\n\n\n", "\n\n")
        updated = updated.strip()
        return (f"{updated}\n" if updated else ""), None

    def _write_atomic(self, path: Path, content: str) -> None:
        """
        Write via a same-directory temp file, fsync, and ``os.replace``.

        The fsync-before-replace matches the repo's durable-write idiom
        (install_ledger, sandbox config writes): a crash cannot commit
        the rename with unflushed data.

        :param path: Target memory file.
        :param content: Full new content.
        """
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self._memory_dir, suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise
