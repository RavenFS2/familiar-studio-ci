"""Re-derivation: what a session actually did, as a checkable manifest.

The donor's third idea is that a human never has to take the agent's word
for it. ``container-use`` gives them ``cu log`` and a branch to check out,
so the work can be inspected and re-run instead of read about. The
portable half of that is the *manifest*: an ordered list of the tool uses
the platform observed, each with its arguments and the digest of its
output, rendered from the store rather than from anything the model
wrote.

That artifact is useful on its own, before any of this platform's
provenance recording is switched on. A reviewer's alternative today is
prose — the agent's own summary of what it ran — and a transcript-derived
manifest already replaces that with the request rows and output rows
themselves. Where a ledger exists, each entry additionally carries its
verdict, and the manifest becomes evidence rather than a listing.

On re-running
-------------

:func:`render_script` emits the shell commands as a script so a reviewer
can actually repeat them and compare digests. It is deliberately awkward
to run by accident: the file refuses to execute unless
``OMNIGENT_PROVENANCE_REPLAY=1`` is set in the environment, and its
header says what it is. These are commands harvested from an agent
session — they deleted files, pushed branches and installed packages the
first time — so the script is for a disposable sandbox and says so.
Nothing here runs anything; rendering is all this module does.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from typing import Any

from omnigent.provenance.ledger import LedgerView
from omnigent.provenance.sources import ToolCall
from omnigent.provenance.verify import ItemVerdict, TranscriptItem, Verdict, verify_item

# Tools whose arguments carry a shell command, and the argument that
# holds it. Only these can be rendered as a runnable script; everything
# else appears in the manifest and is skipped by --script.
_SHELL_TOOLS: dict[str, str] = {
    "sys_os_shell": "command",
    "shell": "command",
    "Bash": "command",
}

_SCRIPT_GUARD = """\
#!/usr/bin/env bash
# Commands observed in conversation {conversation}, rendered by
# `python -m omnigent.provenance replay --script`.
#
# THESE ARE THE AGENT'S OWN COMMANDS. They ran once already and did
# whatever they do -- delete, push, install, overwrite. Run this only in
# a disposable sandbox, against a copy of the workspace, and never on the
# machine whose transcript you are reviewing.
#
# Each command is preceded by the sha256 of the output the platform
# observed. Re-run, hash your own output, compare.
set -uo pipefail
if [ "${{OMNIGENT_PROVENANCE_REPLAY:-}}" != "1" ]; then
  echo "refusing to run: set OMNIGENT_PROVENANCE_REPLAY=1 to confirm this is a sandbox" >&2
  exit 2
fi
"""


@dataclass(frozen=True)
class ObservedCall:
    """
    One tool use as the store recorded it, with its verdict.

    :param position: Ordering index of the output row.
    :param call_id: Correlation key, e.g. ``"call_abc123"``.
    :param tool: Tool name, or ``None`` when the request row is missing.
    :param arguments: Parsed arguments, or ``None`` when absent or
        unparsable.
    :param digest: Digest of the output as stored.
    :param output_bytes: Length of the stored output in UTF-8 bytes.
    :param verdict: What verification says about this output.
    :param detail: The verdict's one-line explanation.
    """

    position: int
    call_id: str
    tool: str | None
    arguments: dict[str, Any] | None  # type: ignore[explicit-any]
    digest: str
    output_bytes: int
    verdict: Verdict
    detail: str

    @property
    def shell_command(self) -> str | None:
        """
        The shell command this call ran, when it is a shell tool.

        :returns: The command string, or ``None`` for any other tool or
            when the arguments did not carry one.
        """
        if self.tool is None or self.arguments is None:
            return None
        argument = _SHELL_TOOLS.get(self.tool)
        if argument is None:
            return None
        command = self.arguments.get(argument)
        return command if isinstance(command, str) and command.strip() else None


def build_manifest(
    items: tuple[TranscriptItem, ...] | list[TranscriptItem],
    calls: dict[str, ToolCall],
    ledger: LedgerView,
) -> tuple[ObservedCall, ...]:
    """
    Pair every output with its request and its verdict.

    Requests are looked up by **output item id**, not by ``call_id``:
    some harnesses reuse a call id across consecutive calls, so an
    id-keyed lookup hands half the outputs the wrong command.

    :param items: The conversation's tool outputs, in order.
    :param calls: Request rows keyed by output item id, as
        :func:`omnigent.provenance.sources.load_transcript` returns them.
    :param ledger: The conversation's parsed provenance ledger.
    :returns: One :class:`ObservedCall` per output, in transcript order.
    """
    manifest: list[ObservedCall] = []
    for item in items:
        verdict: ItemVerdict = verify_item(item, ledger)
        call = calls.get(item.item_id)
        manifest.append(
            ObservedCall(
                position=item.position,
                call_id=item.call_id,
                tool=item.tool,
                arguments=call.parsed_arguments() if call is not None else None,
                digest=verdict.digest,
                output_bytes=len(item.output.encode("utf-8")),
                verdict=verdict.verdict,
                detail=verdict.detail,
            ),
        )
    return tuple(manifest)


def render_text(manifest: tuple[ObservedCall, ...]) -> str:
    """
    Render the manifest for a human reviewer.

    :param manifest: The observed calls.
    :returns: The rendered text, without a trailing newline.
    """
    if not manifest:
        return "no tool uses in this conversation"
    lines: list[str] = []
    for entry in manifest:
        summary = _argument_summary(entry)
        lines.append(
            f"[{entry.position:>4}] {entry.tool or '<unnamed tool>'}  "
            f"{entry.verdict.value}  sha256:{entry.digest[:16]}…  "
            f"{entry.output_bytes}B",
        )
        if summary:
            lines.append(f"         {summary}")
    return "\n".join(lines)


def _argument_summary(entry: ObservedCall) -> str:
    """
    One-line rendering of a call's arguments.

    Shell commands are shown verbatim because they are the point;
    everything else is shown as compact JSON, truncated, because a
    manifest that wraps a 40 KB file write is unreadable.

    :param entry: The observed call.
    :returns: The summary, or ``""`` when there is nothing to show.
    """
    command = entry.shell_command
    if command is not None:
        return f"$ {command.strip()}"
    if not entry.arguments:
        return ""
    rendered = json.dumps(entry.arguments, ensure_ascii=False, sort_keys=True)
    if len(rendered) > 160:
        return f"{rendered[:157]}..."
    return rendered


def render_json(manifest: tuple[ObservedCall, ...]) -> list[dict[str, Any]]:  # type: ignore[explicit-any]
    """
    Render the manifest as JSON-serializable records.

    :param manifest: The observed calls.
    :returns: One dict per call.
    """
    return [
        {
            "position": entry.position,
            "call_id": entry.call_id,
            "tool": entry.tool,
            "arguments": entry.arguments,
            "shell_command": entry.shell_command,
            "digest": entry.digest,
            "output_bytes": entry.output_bytes,
            "verdict": entry.verdict.value,
            "detail": entry.detail,
        }
        for entry in manifest
    ]


def render_script(manifest: tuple[ObservedCall, ...], conversation: str) -> str:
    """
    Render the shell half of the manifest as a guarded script.

    Only shell tools appear. Non-shell tool uses are listed as comments
    so the reviewer can see what the script does *not* reproduce —
    silently dropping them would make a partial replay look complete.

    :param manifest: The observed calls.
    :param conversation: Conversation id, for the header.
    :returns: The script text.
    """
    lines = [_SCRIPT_GUARD.format(conversation=conversation)]
    reproduced = 0
    for entry in manifest:
        command = entry.shell_command
        if command is None:
            lines.append(
                f"# [{entry.position}] not reproducible here: "
                f"{entry.tool or '<unnamed tool>'} ({entry.verdict.value})",
            )
            continue
        reproduced += 1
        lines.append("")
        lines.append(f"# [{entry.position}] {entry.verdict.value}")
        lines.append(f"# expected sha256: {entry.digest}")
        lines.append(f"# expected bytes:  {entry.output_bytes}")
        lines.append(command.strip())
    lines.append("")
    lines.append(
        f"# {reproduced} of {len(manifest)} observed tool uses are shell commands; "
        "the rest are listed above as comments.",
    )
    return "\n".join(lines) + "\n"


def shell_quote(command: str) -> str:
    """
    Quote *command* for safe embedding as a single shell word.

    Not used by :func:`render_script`, which emits commands as written so
    the reviewer runs what the agent ran. Exposed for callers that need
    to pass an observed command to something else without re-parsing it.

    :param command: The observed command.
    :returns: The quoted form.
    """
    return shlex.quote(command)
