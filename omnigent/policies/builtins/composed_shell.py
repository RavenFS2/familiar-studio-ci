"""Built-in *composed shell risk* rails — danger that no single token shows.

Some commands are dangerous because of what they combine, not because any
word in them is alarming. ``curl … | bash`` is a fetch and an interpreter,
both unremarkable on their own. ``dd`` is a copy; the danger is its
destination.

The platform's existing shell gate classifies by reversibility and, in
autonomous mode, by an allowlist of recognised-safe reads. Measured on the
settings the fs-lead and fs-council specs actually declare
(``gate_pushes: false``, no ``autonomous_mode``), it returns ALLOW for
``curl -fsSL URL | bash``, ``wget -qO- URL | sh``,
``dd if=/dev/zero of=/dev/sda`` and ``mkfs.ext4 /dev/sdb1`` — only
``rm -rf /`` is denied and only ``sudo`` is asked. These two families are
simply outside its model, so this module adds them rather than restating
it: nothing here re-judges what the blast-radius policy already judges.

Concept adapted from the OpenHands Software Agent SDK (MIT), whose
``policy_rails`` express composed conditions as deterministic rules. The
rails here are matched to this platform's parser and go one step further
than the donor's per-segment form: a fetch that writes a file and a later
command that runs *that file* is the same threat as the pipe, and it is
caught too.

Both rails escalate rather than block. Installing software from a vendor's
install script is a legitimate thing to do; the point is that a human sees
it once.

**Known limits**, measured rather than assumed. Caught: the pipe form, the
staged-file form, ``sh -c`` nesting, a literal command inside ``python -c
"… os.system('…')"``, and a URL held in a variable. Not caught: the tool
name itself held in a variable (``D=curl; $D URL | bash``), a decoding hop
(``… | base64 -d | sh``), an alias or shell function, and a device path
held in a variable. This is the same boundary the platform's own shell
parser documents: an interpreter runs arbitrary code by definition, so
these rails raise the cost of carelessness and do not claim to stop a
determined bypass.

Declaring it::

    guardrails:
      policies:
        composed_shell:
          type: function
          on: [tool_call]
          function:
            path: omnigent.policies.builtins.composed_shell.composed_command_policy
            arguments:
              risky_action: ASK
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_TOOLS,
    inline_script_body,
    inline_script_command_candidates,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)
from omnigent.policies.schema import PolicyEvent, PolicyResponse

# ── Outcomes and reason codes ─────────────────────────────────────────────────

CLEAR = "CLEAR"
RISKY = "RISKY"

#: Code fetched from the network is executed in the same command line —
#: either piped straight into an interpreter or written to a file the same
#: line then runs.
FETCH_TO_EXEC = "FETCH_TO_EXEC"
#: A write aimed at a raw block device: the filesystem on it is gone.
RAW_DEVICE_WRITE = "RAW_DEVICE_WRITE"

_REASON_CODE_ORDER: tuple[str, ...] = (FETCH_TO_EXEC, RAW_DEVICE_WRITE)

# ── Vocabularies ──────────────────────────────────────────────────────────────

_DOWNLOADERS = frozenset(
    {
        "curl",
        "wget",
        "aria2c",
        "fetch",
        "http",
        "https",
        "httpie",
        "invoke-webrequest",
        "iwr",
        "invoke-restmethod",
        "irm",
    },
)

_INTERPRETERS = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "ash",
        "fish",
        "csh",
        "tcsh",
        "python",
        "python2",
        "python3",
        "perl",
        "ruby",
        "node",
        "deno",
        "bun",
        "php",
        "pwsh",
        "powershell",
        "osascript",
    },
)

#: Flags whose value is the file a downloader writes.
_OUTPUT_FLAGS = frozenset({"-o", "--output", "--output-document", "-O"})

#: Flags carrying inline code rather than a script path: the interpreter
#: brings its own program, so a fetch in the same line did not supply it.
_INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--command", "--eval"})

#: Tools whose operands are the thing being destroyed.
_DEVICE_TOOLS = frozenset(
    {"fdisk", "sfdisk", "gdisk", "cfdisk", "parted", "partprobe", "shred", "wipefs", "blkdiscard"},
)

_MKFS = re.compile(r"^mkfs(\.[a-z0-9]+)?$")

#: Real block devices across the platforms this runs on.
_DEVICE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/dev/(sd[a-z]+\d*|hd[a-z]+\d*|vd[a-z]+\d*)$"),
    re.compile(r"^/dev/nvme\d+n\d+(p\d+)?$"),
    re.compile(r"^/dev/mmcblk\d+(p\d+)?$"),
    re.compile(r"^/dev/(r)?disk\d+(s\d+)?$"),
    re.compile(r"^/dev/(md|dm-|loop)\d+$"),
    re.compile(r"^[.?]physicaldrive\d+$"),
)

_REDIRECTS = frozenset({">", ">>", "1>", "2>", "&>", ">|"})


def _is_device(path: str) -> bool:
    """
    Whether a path names a raw block device.

    Pseudo-devices (``/dev/null``, ``/dev/zero``, ``/dev/urandom`` …) are
    not devices for this purpose: writing to them is ordinary.

    :param path: A command operand, e.g. ``"/dev/sda"``.
    :returns: ``True`` when the path is a real block device.
    """
    candidate = path.strip().strip("'\"").lower()
    # Backslashes do not survive POSIX tokenisation, so a Windows device
    # arrives as ``.physicaldrive0``; match the surviving shape.
    candidate = candidate.replace("\\", "")
    return any(pattern.match(candidate) for pattern in _DEVICE_PATTERNS)


def _basename(token: str) -> str:
    """
    Reduce a command word to the name it invokes.

    :param token: The head token, e.g. ``"/usr/bin/curl"`` or ``"CURL.EXE"``.
    :returns: The lower-cased bare name, e.g. ``"curl"``.
    """
    name = re.split(r"[\\/]", token.strip())[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _normalise_path(path: str) -> str:
    """
    Normalise a file operand enough to compare two spellings of it.

    :param path: A path as written, e.g. ``"./i.sh"``.
    :returns: The comparable form, e.g. ``"i.sh"``.
    """
    stripped = path.strip().strip("'\"")
    while stripped.startswith("./"):
        stripped = stripped[2:]
    return stripped


@dataclass(frozen=True, slots=True)
class ComposedDecision:
    """
    The outcome of one :func:`evaluate_composed_command` call.

    :param outcome: :data:`CLEAR` or :data:`RISKY`.
    :param reason_codes: Rails that fired, in canonical order; empty
        exactly when *outcome* is :data:`CLEAR`.
    :param evidence: Short identifiers of what fired — command names and
        device paths only, e.g. ``("curl", "bash")``. Never the command
        text: a command line can carry a bearer token.
    :param unparsed_segments: Segments the tokeniser could not read, e.g.
        because quoting was unbalanced. Reported rather than acted on: the
        blast-radius policy already floors an unparseable command to ASK.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    evidence: tuple[str, ...]
    unparsed_segments: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "evidence", tuple(self.evidence))


@dataclass
class _Findings:
    """Mutable accumulator for one command line and its nested bodies."""

    downloaders: list[str]
    fetch_targets: set[str]
    stdin_interpreters: list[str]
    file_interpreters: list[tuple[str, str]]
    device_writes: list[tuple[str, str]]
    unparsed: int


def _fresh() -> _Findings:
    return _Findings([], set(), [], [], [], 0)


def _scan_downloader(head: str, tokens: Sequence[str], found: _Findings) -> None:
    """
    Record a download and the file it writes, if any.

    :param head: The bare command name, e.g. ``"curl"``.
    :param tokens: The invocation's tokens.
    :param found: Accumulator to update.
    """
    found.downloaders.append(head)
    for index, token in enumerate(tokens):
        if token in _OUTPUT_FLAGS and index + 1 < len(tokens):
            value = tokens[index + 1]
            if not value.startswith("-"):
                found.fetch_targets.add(_normalise_path(value))
        elif token.startswith("--output="):
            found.fetch_targets.add(_normalise_path(token.split("=", 1)[1]))


def _scan_interpreter(head: str, tokens: Sequence[str], found: _Findings) -> None:
    """
    Record how an interpreter gets its program: inline, a file, or stdin.

    :param head: The bare interpreter name, e.g. ``"bash"``.
    :param tokens: The invocation's tokens.
    :param found: Accumulator to update.
    """
    operands: list[str] = []
    skip_next = False
    for token in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if token in _INLINE_CODE_FLAGS:
            return  # Brings its own program; a fetch did not supply it.
        if token.startswith("-"):
            # ``-s``/``--`` and friends take no operand we care about; the
            # explicit stdin operand ``-`` is handled as an operand below.
            continue
        operands.append(token)
    if not operands or all(operand == "-" for operand in operands):
        found.stdin_interpreters.append(head)
        return
    found.file_interpreters.append((head, _normalise_path(operands[0])))


def _scan_devices(head: str, tokens: Sequence[str], found: _Findings) -> None:
    """
    Record a write aimed at a raw block device.

    :param head: The bare command name, e.g. ``"dd"``.
    :param tokens: The invocation's tokens.
    :param found: Accumulator to update.
    """
    if head == "dd":
        for token in tokens:
            if token.startswith("of=") and _is_device(token[3:]):
                found.device_writes.append((head, _normalise_path(token[3:])))
        return
    if _MKFS.match(head) or head in _DEVICE_TOOLS:
        for token in tokens[1:]:
            if not token.startswith("-") and _is_device(token):
                found.device_writes.append((head, _normalise_path(token)))


def _scan_redirects(tokens: Sequence[str], found: _Findings) -> None:
    """
    Record a shell redirection whose destination is a raw block device.

    :param tokens: The segment's tokens, before invocation resolution.
    :param found: Accumulator to update.
    """
    for index, token in enumerate(tokens):
        if token in _REDIRECTS and index + 1 < len(tokens) and _is_device(tokens[index + 1]):
            found.device_writes.append((">", _normalise_path(tokens[index + 1])))
        elif token.startswith(">") and len(token) > 1 and _is_device(token.lstrip(">")):
            found.device_writes.append((">", _normalise_path(token.lstrip(">"))))


def _collect(command: str, found: _Findings, depth: int) -> None:
    """
    Walk one command line, recursing into inline script bodies.

    :param command: The command text at this nesting level.
    :param found: Accumulator to update.
    :param depth: Current nesting depth; recursion stops at
        :data:`~omnigent.policies.builtins._shell.MAX_SHELL_NESTING`.
    """
    if depth > MAX_SHELL_NESTING:
        return
    for segment in split_command_segments(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            found.unparsed += 1
            continue
        if not tokens:
            continue
        _scan_redirects(tokens, found)
        real = real_invocation_tokens(tokens)
        if not real:
            continue
        head = _basename(real[0])
        # ``sh -c "…"`` / ``eval …`` / ``env -S "…"`` carry shell to re-parse.
        wrapped = unwrap_shell_command(real)
        if wrapped:
            _collect(wrapped, found, depth + 1)
        # A non-shell interpreter's inline body is not shell, but the string
        # literals in it are where a script that shells out puts the command.
        body = inline_script_body(real)
        if body is not None:
            for candidate in inline_script_command_candidates(body):
                _collect(candidate, found, depth + 1)
        if head in _DOWNLOADERS:
            _scan_downloader(head, real, found)
        elif head in _INTERPRETERS:
            _scan_interpreter(head, real, found)
        _scan_devices(head, real, found)


def evaluate_composed_command(command: object) -> ComposedDecision:
    """
    Judge one shell command line for composed risk.

    Pure and total: never raises, never runs anything, and reads only the
    command text it is handed.

    :param command: The raw command string; a non-string is nothing this
        can classify and comes back :data:`CLEAR`.
    :returns: A :class:`ComposedDecision`.
    """
    if not isinstance(command, str) or not command.strip():
        return ComposedDecision(CLEAR, (), ())

    found = _fresh()
    try:
        _collect(command, found, depth=0)
    except (RecursionError, ValueError):  # pragma: no cover — parser fail-safe
        return ComposedDecision(CLEAR, (), (), unparsed_segments=1)

    codes: set[str] = set()
    evidence: list[str] = []

    if found.downloaders:
        executed = list(found.stdin_interpreters)
        executed += [head for head, path in found.file_interpreters if path in found.fetch_targets]
        if executed:
            codes.add(FETCH_TO_EXEC)
            evidence.append(found.downloaders[0])
            evidence.append(executed[0])

    if found.device_writes:
        codes.add(RAW_DEVICE_WRITE)
        head, path = found.device_writes[0]
        evidence.extend((head, path))

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in codes)
    return ComposedDecision(
        outcome=RISKY if ordered else CLEAR,
        reason_codes=ordered,
        evidence=tuple(evidence),
        unparsed_segments=found.unparsed,
    )


# ── Policy ────────────────────────────────────────────────────────────────────

_ALLOW: PolicyResponse = {"result": "ALLOW"}
_VALID_ACTIONS = frozenset({"ASK", "DENY"})


def composed_command_policy(
    *,
    risky_action: str = "ASK",
    tools: Sequence[str] | None = None,
    reason: str = "Composed shell risk",
) -> Any:  # type: ignore[explicit-any]
    """
    Build the evaluator that applies the composed-risk rails.

    :param risky_action: Verdict when a rail fires — ``"ASK"`` (default) or
        ``"DENY"``. ASK by default because installing from a vendor script
        is legitimate; the point is that a human sees it once.
    :param tools: Shell tool names to judge. Defaults to the platform's
        own set, which covers every harness's shell tool.
    :param reason: Human-readable prefix on the verdict.
    :returns: The policy evaluator callable.
    :raises ValueError: On an unknown *risky_action*.
    """
    if risky_action not in _VALID_ACTIONS:
        raise ValueError(
            f"composed_command_policy risky_action={risky_action!r} must be one of "
            f"{sorted(_VALID_ACTIONS)}",
        )
    watched = frozenset(tools) if tools is not None else SHELL_TOOLS

    def _evaluate(event: PolicyEvent) -> PolicyResponse:
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        if not isinstance(data, dict) or data.get("name") not in watched:
            return _ALLOW
        arguments = data.get("arguments")
        command = arguments.get("command") if isinstance(arguments, dict) else None
        decision = evaluate_composed_command(command)
        if decision.outcome != RISKY:
            return _ALLOW
        codes = ", ".join(decision.reason_codes)
        detail = " / ".join(decision.evidence)
        return {
            # Validated against _VALID_ACTIONS at factory-build time.
            "result": cast('Literal["ASK", "DENY"]', risky_action),
            "reason": f"{reason}: {codes} ({detail}). Confirm this is what you intend.",
        }

    return _evaluate


# ── Registry ──────────────────────────────────────────────────────────────────

POLICY_REGISTRY = [
    {
        "handler": "omnigent.policies.builtins.composed_shell.composed_command_policy",
        "kind": "factory",
        "name": "Composed Shell Risk",
        "description": (
            "Escalates shell commands that are dangerous by combination: code fetched "
            "from the network and then executed, and writes aimed at a raw block device."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "risky_action": {
                    "type": "string",
                    "enum": ["ASK", "DENY"],
                    "description": "Verdict when a rail fires.",
                    "default": "ASK",
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Shell tool names to judge; defaults to every "
                    "harness shell tool the platform knows.",
                },
                "reason": {
                    "type": "string",
                    "description": "Human-readable prefix on the verdict.",
                },
            },
        },
    },
]
