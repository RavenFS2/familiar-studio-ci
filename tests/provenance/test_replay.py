"""Tests for the observed-tool-use manifest and its renderings.

The manifest is the artifact a reviewer reads instead of the agent's own
summary, so the tests care about two things: that it says what actually
happened (right command against right output), and that the runnable
rendering cannot be run by accident.
"""

from __future__ import annotations

from omnigent.provenance.ledger import ATTESTATION_KEY, COUNT_KEY, RECORDS_KEY, read_ledger
from omnigent.provenance.records import ToolResultRecord
from omnigent.provenance.replay import (
    build_manifest,
    render_json,
    render_script,
    render_text,
    shell_quote,
)
from omnigent.provenance.sources import ToolCall
from omnigent.provenance.verify import TranscriptItem, Verdict


def _ledger(*payloads: str, tool: str = "sys_os_shell") -> object:
    """
    Build a ledger view holding records for *payloads*.

    :param payloads: Observed outputs.
    :param tool: Tool the records are attributed to.
    :returns: The parsed ledger view.
    """
    records = [
        ToolResultRecord.observe(payload=payload, tool=tool, now=index).to_state_value()
        for index, payload in enumerate(payloads)
    ]
    return read_ledger(
        {
            ATTESTATION_KEY: {"recorder": "tests.recorder", "max_records": 10},
            RECORDS_KEY: records,
            COUNT_KEY: len(records),
        },
    )


def _pair(
    output: str,
    *,
    tool: str = "sys_os_shell",
    command: str = "ls -la",
    item_id: str = "fco_1",
) -> tuple[TranscriptItem, dict[str, ToolCall]]:
    """
    Build one output item and its request row.

    :param output: Stored output.
    :param tool: Tool name.
    :param command: Shell command in the arguments.
    :param item_id: Output item id.
    :returns: ``(item, calls_by_item_id)``.
    """
    item = TranscriptItem(
        item_id=item_id,
        call_id="call_1",
        output=output,
        position=0,
        tool=tool,
    )
    call = ToolCall(
        call_id="call_1",
        tool=tool,
        arguments='{"command": ' + f'"{command}"' + "}",
        position=0,
    )
    return item, {item_id: call}


def test_the_manifest_pairs_output_command_and_verdict() -> None:
    """One entry per output, carrying what a reviewer needs to check it."""
    item, calls = _pair("total 0")

    (entry,) = build_manifest([item], calls, _ledger("total 0"))

    assert entry.tool == "sys_os_shell"
    assert entry.shell_command == "ls -la"
    assert entry.verdict is Verdict.PROVENANCED
    assert entry.output_bytes == 7


def test_an_output_with_no_request_row_still_appears() -> None:
    """Dropping it would make a partial manifest look complete."""
    item = TranscriptItem(item_id="fco_1", call_id="orphan", output="x", position=3)

    (entry,) = build_manifest([item], {}, _ledger())

    assert entry.tool is None
    assert entry.arguments is None
    assert entry.shell_command is None


def test_a_non_shell_tool_has_no_command_but_keeps_its_arguments() -> None:
    """The manifest covers every tool; only shell tools are runnable."""
    item = TranscriptItem(item_id="fco_1", call_id="c", output="{}", position=0, tool="web_fetch")
    calls = {"fco_1": ToolCall(call_id="c", tool="web_fetch", arguments='{"url": "x"}')}

    (entry,) = build_manifest([item], calls, _ledger())

    assert entry.shell_command is None
    assert entry.arguments == {"url": "x"}


def test_an_empty_shell_command_is_not_offered_as_runnable() -> None:
    """Whitespace is not a command."""
    item, calls = _pair("out", command="   ")

    (entry,) = build_manifest([item], calls, _ledger("out"))

    assert entry.shell_command is None


# ── renderings ──────────────────────────────────────────────────────────────


def test_the_text_rendering_shows_the_command_and_the_verdict() -> None:
    """What a reviewer reads."""
    item, calls = _pair("total 0")

    rendered = render_text(build_manifest([item], calls, _ledger("total 0")))

    assert "sys_os_shell" in rendered
    assert "PROVENANCED" in rendered
    assert "$ ls -la" in rendered


def test_an_empty_manifest_says_so() -> None:
    """Silence would read as "nothing to see"."""
    assert render_text(()) == "no tool uses in this conversation"


def test_long_non_shell_arguments_are_truncated() -> None:
    """A 40 KB file write must not make the manifest unreadable."""
    item = TranscriptItem(
        item_id="fco_1", call_id="c", output="ok", position=0, tool="sys_os_write"
    )
    calls = {
        "fco_1": ToolCall(
            call_id="c",
            tool="sys_os_write",
            arguments='{"content": "' + "x" * 500 + '"}',
        ),
    }

    rendered = render_text(build_manifest([item], calls, _ledger()))

    assert "..." in rendered
    assert len(max(rendered.splitlines(), key=len)) < 200


def test_the_json_rendering_carries_every_field() -> None:
    """The machine-readable half."""
    item, calls = _pair("total 0")

    (record,) = render_json(build_manifest([item], calls, _ledger("total 0")))

    assert record["tool"] == "sys_os_shell"
    assert record["shell_command"] == "ls -la"
    assert record["verdict"] == "PROVENANCED"
    assert record["arguments"] == {"command": "ls -la"}
    assert len(record["digest"]) == 64


# ── the script ──────────────────────────────────────────────────────────────


def test_the_script_refuses_to_run_without_an_explicit_confirmation() -> None:
    """These are the agent's own commands; a stray ``| sh`` must be inert."""
    item, calls = _pair("total 0")

    script = render_script(build_manifest([item], calls, _ledger("total 0")), "conv123")

    assert "OMNIGENT_PROVENANCE_REPLAY" in script
    assert "exit 2" in script
    assert "disposable sandbox" in script


def test_the_script_states_the_expected_digest_for_each_command() -> None:
    """Re-running is only useful if you can compare the result."""
    item, calls = _pair("total 0")
    manifest = build_manifest([item], calls, _ledger("total 0"))

    script = render_script(manifest, "conv123")

    assert f"# expected sha256: {manifest[0].digest}" in script
    assert "ls -la" in script


def test_non_shell_tool_uses_are_listed_as_comments_not_dropped() -> None:
    """A partial replay must not look like a complete one."""
    shell_item, shell_calls = _pair("out", item_id="fco_1")
    other = TranscriptItem(
        item_id="fco_2", call_id="c2", output="{}", position=1, tool="web_fetch"
    )

    script = render_script(build_manifest([shell_item, other], shell_calls, _ledger("out")), "c")

    assert "# [1] not reproducible here: web_fetch" in script
    assert "1 of 2 observed tool uses are shell commands" in script


def test_shell_quote_is_available_for_callers_that_need_it() -> None:
    """The script emits commands as written; other callers may not."""
    assert shell_quote("rm -rf /") == "'rm -rf /'"
