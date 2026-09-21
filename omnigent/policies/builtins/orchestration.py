"""Bounds and blast-radius policies for the coding orchestrator.

Each public function is a :class:`FunctionPolicy` *factory*: it takes the
YAML ``factory_params`` as keyword arguments and returns an evaluator
callable ``fn(event[, config]) -> {"result": ..., "reason": ...}``.
The evaluators run runner-side at tool dispatch
(``omnigent/runner/policy.py``) and add no server routes.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_TOOLS,
    command_basename,
    inline_script_body,
    inline_script_command_candidates,
    is_unresolved_invocation,
    normalize_command_name,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)
from omnigent.policies.builtins.safety import WRITE_TOOLS
from omnigent.policies.sandbox_context import confines_writes

# Heterogeneous JSON-shaped maps — the V0 policy event + decision payloads.
_Json: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# A ready ALLOW decision (the common case — most tool calls pass).
_ALLOW: _Json = {"result": "ALLOW"}


def _decision(result: str, reason: str) -> _Json:
    """
    Build a Service-Policies-V0 decision dict.

    :param result: One of ``"ALLOW"``, ``"DENY"``, ``"ASK"``.
    :param reason: Human-readable explanation surfaced to the user
        (shown on ASK prompts and DENY messages), e.g.
        ``"git push is gated; approve to proceed."``.
    :returns: A decision dict, e.g.
        ``{"result": "ASK", "reason": "..."}``.
    """
    return {"result": result, "reason": reason}


def _tool_call(event: _Json, tool_names: Collection[str]) -> _Json | None:
    """
    Return the args dict of a matching ``tool_call`` event, else ``None``.

    :param event: A V0 event dict with ``type`` and ``data`` keys. For a
        tool call, ``data`` is ``{"name": "<name>", "arguments": {...}}``.
    :param tool_names: Tool names this policy acts on, e.g.
        ``{"sys_os_write", "sys_os_edit"}``.
    :returns: The ``args`` dict when *event* is a ``tool_call`` for one
        of *tool_names*, otherwise ``None`` (caller should ALLOW).
    """
    if event.get("type") != "tool_call":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or data.get("name") not in tool_names:
        return None
    args = data.get("arguments")
    return args if isinstance(args, dict) else {}


# Catastrophic, effectively-irreversible commands — always DENY. ``rm`` and
# ``git push`` are NOT here: a single regex missed split/long flag forms
# (``rm -r -f``, ``rm --recursive --force``), root children (``rm -rf /etc``),
# and force/delete refspecs (``git push origin +main`` / ``--delete``). They are
# classified by the flag/refspec-robust helpers below instead.
_DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgit\b.*\breset\s+--hard\s+\w+/"),  # hard-reset to a remote ref
)

# Outward / destructive but recoverable — ASK the human first.
_ASK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+delete)\b"),
    re.compile(r"\b(kubectl|helm|terraform|databricks)\b.*\b(apply|deploy|destroy|delete)\b"),
)

_GIT_GLOBAL_VALUE_OPTS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_PUSH_SHORT_VALUE_OPTS: frozenset[str] = frozenset({"o"})
# Kept identical (by identity) to the shared :data:`SHELL_TOOLS` so the
# sibling shell-surface policies (github / working_dir) provably gate the same
# interactive-shell tool set — the drift guard in the test suite asserts
# ``_SHELL_TOOLS is SHELL_TOOLS``.
_SHELL_TOOLS: frozenset[str] = SHELL_TOOLS
# The tools :func:`blast_radius` actually classifies: the interactive shells
# PLUS ``sys_os_process_start``, which runs a command string exactly like a
# shell and would otherwise be an ungated path to ``rm -rf /`` /
# ``git push --force``. It is gated only by the blast-radius classifier (not by
# the git/working-dir shell-surface policies, whose concern is the interactive
# shell), so it lives here rather than in the shared :data:`SHELL_TOOLS`.
_BLAST_RADIUS_TOOLS: frozenset[str] = SHELL_TOOLS | {"sys_os_process_start"}
# ``gh`` global flags that consume a following value (``gh --repo o/r pr
# merge`` / ``gh -R o/r release delete``); resolved past so a global flag
# before the subcommand cannot hide an outward action from the gate.
_GH_GLOBAL_VALUE_OPTS: frozenset[str] = frozenset({"-R", "--repo"})
# ``find`` ACTION primaries that RUN a command or delete matches — the payload
# is constructed per match and not parseable here, so any ``find`` carrying one
# escalates (a command runner we cannot see into), exactly like ``xargs``.
_FIND_ACTION_PRIMARIES: frozenset[str] = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete"}
)

# Environment variables whose VALUE is executed as a command (or loaded as
# code) by the program that reads them. An ``ENV=value cmd`` prefix naming one
# of these turns an innocuous-looking ``git log`` into whatever the pager
# says, so such a prefix escalates like an unmodelled wrapper instead of
# merely losing the recognized-safe label.
_CODE_EXECUTING_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_PAGER",
        "GIT_EDITOR",
        "GIT_SEQUENCE_EDITOR",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_ASKPASS",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_EXEC_PATH",
        "PAGER",
        "EDITOR",
        "VISUAL",
        "LESSOPEN",
        "LESSCLOSE",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "BASH_ENV",
        "ENV",
        "PROMPT_COMMAND",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "PERL5OPT",
        "PERL5LIB",
        "NODE_OPTIONS",
        "RUBYOPT",
        "SSH_ASKPASS",
        "SUDO_ASKPASS",
    }
)

# ``git -c <key>=<value>`` keys whose VALUE git hands to a shell (or runs as a
# program) — with or without a leading ``!``. ``core.pager=rm -rf /`` runs
# ``rm`` the moment ``git log`` produces output. Matched case-insensitively as
# regexes so the per-tool / per-driver variants (``diff.<name>.command``,
# ``filter.<name>.clean``) are covered without enumerating names.
_GIT_COMMAND_VALUED_KEYS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^core\.(pager|editor|sshcommand|askpass|hookspath|fsmonitor|alternaterefscommand|attributesfile|excludesfile|gitproxy)$",
        r"^credential(\..+)?\.helper$",
        r"^(diff|difftool|merge|mergetool)\..+\.(command|cmd|driver|textconv)$",
        r"^diff\.external$",
        r"^filter\..+\.(clean|smudge|process)$",
        r"^(sequence|core)\.editor$",
        r"^gpg(\..+)?\.program$",
        r"^pager\..+$",
        r"^(uploadpack|receive)\..+$",
        r"^remote\..+\.(uploadpack|receivepack|proxy)$",
        r"^include(if\..+)?\.path$",
        r"^ssh\.variant$",
        r"^http\..*(proxy|sslcert|sslkey|cainfo)$",
        r"^url\..+\.insteadof$",
        r"^url\..+\.pushinsteadof$",
    )
)

# PowerShell cmdlets (and their built-in aliases) that delete; a recursive
# invocation is classified exactly like ``rm -r``. Lower-case, matched after
# ``normalize_command_name``.
_POWERSHELL_DELETE_CMDLETS: frozenset[str] = frozenset(
    {"remove-item", "ri", "rd", "rmdir", "del", "erase"}
)
# PowerShell cmdlets whose effect is host-wide and irreversible: never a
# recoverable ASK.
_POWERSHELL_CATASTROPHIC_CMDLETS: frozenset[str] = frozenset(
    {
        "format-volume",
        "clear-disk",
        "initialize-disk",
        "remove-partition",
        "clear-recyclebin",
        "stop-computer",
        "restart-computer",
        "remove-computer",
        "reset-computermachinepassword",
        "clear-eventlog",
    }
)
# PowerShell cmdlets that reconfigure the host or run code the policy cannot
# see: a human decides.
_POWERSHELL_RISKY_CMDLETS: frozenset[str] = frozenset(
    {
        "set-executionpolicy",
        "clear-content",
        "remove-itemproperty",
        "set-itemproperty",
        "new-itemproperty",
        "remove-service",
        "stop-service",
        "set-service",
        "unregister-scheduledtask",
        "register-scheduledtask",
        "disable-windowsoptionalfeature",
        "enable-windowsoptionalfeature",
        "set-mppreference",
        "add-mppreference",
        "new-localuser",
        "remove-localuser",
        "add-localgroupmember",
        "set-netfirewallprofile",
        "new-netfirewallrule",
        "remove-netfirewallrule",
    }
)
# PowerShell command runners whose payload is constructed at runtime
# (``iex (iwr https://…)``): opaque, like ``xargs``.
_POWERSHELL_OPAQUE_RUNNERS: frozenset[str] = frozenset(
    {
        "invoke-expression",
        "iex",
        "invoke-command",
        "icm",
        "start-process",
        "saps",
        "start",
        "start-job",
        "sajb",
        "invoke-wmimethod",
        "invoke-cimmethod",
    }
)
# Classic Windows console tools (``cmd.exe`` builtins and system utilities)
# with an irreversible, host-wide effect.
_CMD_CATASTROPHIC_TOOLS: frozenset[str] = frozenset(
    {"format", "diskpart", "bcdedit", "vssadmin", "wbadmin", "cipher", "sfc", "bootrec"}
)
# ``cmd.exe`` tools that change the host or accounts: a human decides.
_CMD_RISKY_TOOLS: frozenset[str] = frozenset(
    {"reg", "schtasks", "sc", "net", "netsh", "wevtutil", "takeown", "icacls", "attrib", "wmic"}
)
# Matches a bare ``VAR=value`` env-assignment token — the same shape
# :func:`~omnigent.policies.builtins._shell.real_invocation_tokens` skips to
# find the real command. Used to detect an env-assignment prefix on an
# invocation (see the :class:`_Invocation` ``had_env_prefix`` field): such a
# prefix can retarget what a bare command NAME resolves to (``PATH=...``) or
# otherwise influence its behavior, so it disqualifies the recognized-safe
# fast path even though it never appears in the invocation's own tokens.
_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")

# Command basenames that are unconditionally read-only / side-effect-free
# regardless of their flags — no combination of standard flags makes any of
# these mutate the filesystem, git state, or a remote. Used only when
# ``autonomous_mode`` is enabled (see :func:`blast_radius` / :func:`_is_recognized_safe`)
# to recognize a fully-safe command by structure; a command NOT in this set is
# not thereby unsafe, it simply falls through to the ordinary default-allow
# behavior (see :func:`blast_radius`) without the recognized-safe fast path.
# Deliberately excludes ``pytest`` (executes arbitrary project Python, not a
# verified-safe read by structure) — never recognized-safe. ``awk`` and
# ``sed`` are excluded too, structurally rather than by patching their flag
# surface: both are small embedded scripting languages whose SCRIPT TEXT (not
# just their CLI flags) can write files or run a shell command (``awk``'s
# ``print > "file"`` / ``system(...)`` / ``getline``; ``sed``'s ``w``/``W``
# (write) and ``e`` (execute) script commands, or an ``s///e`` substitution
# flag) — auditing that surface via flag/substring checks chases an
# open-ended language grammar rather than a fixed flag set, so neither is
# ever recognized-safe here, regardless of arguments (see
# :func:`_is_recognized_safe`'s docstring for the fuller rationale). ``date``
# and ``hostname`` are ALSO excluded from this unconditional set — despite
# looking like read-only info commands, each has a mutating form
# (``date -s``/``--set`` sets the system clock; ``hostname NEWNAME`` sets the
# machine's hostname). ``printf`` too: bash's ``printf`` BUILTIN accepts
# ``-v NAME`` to store its formatted output into shell variable *NAME*
# (e.g. ``printf -v PATH .`` clobbers ``$PATH``) instead of writing to
# stdout — a mutation of the calling shell's own state with neither a
# redirection character nor an env-assignment prefix, so it slips past both
# of those universal checks. Each of these three gets its own dedicated
# ``_<name>_is_safe`` predicate below instead, alongside the other
# flag-sensitive commands.
_SAFE_READ_COMMANDS: frozenset[str] = frozenset(
    {
        "ls",
        "dir",
        "cat",
        "less",
        "more",
        "head",
        "tail",
        "wc",
        "diff",
        "tree",
        "file",
        "stat",
        "du",
        "df",
        "ps",
        "pwd",
        "echo",
        "whoami",
        "id",
        "uname",
        "which",
        "type",
        "env",
        "printenv",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "cksum",
        "nproc",
        "true",
        "false",
        "tty",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "cut",
        "tr",
        "column",
        "jq",
    }
)
# Shell metacharacters that disqualify ANY invocation (including a plain
# :data:`_SAFE_READ_COMMANDS` member) from the recognized-safe fast path,
# checked before any per-command dispatch — see :func:`_has_shell_metacharacters`.
# ``<``/``>`` cover every redirection form (``>``, ``>>``, ``>|``, ``<``,
# ``<>``, a duplicated-fd form like ``2>``/``2>&1``, ``&>``, a heredoc
# ``<<``/here-string ``<<<`` — all contain ``<`` or ``>``): a "safe read" like
# ``printf`` becomes a write the instant its output is redirected
# (``printf '...' > ~/.ssh/authorized_keys``), so redirection disqualifies
# regardless of which command it is attached to. A backtick or ``$`` should
# never legitimately remain in a token by the time invocations reach here
# (real command/process substitution is already extracted upstream in
# :mod:`omnigent.policies.builtins._shell`, and single-quoted literal text
# containing one is inert to the shell) — either means the value is not a
# plain literal argument, so it disqualifies too. Chaining operators
# (``&&``/``||``/``;``/a lone ``&``/``|``) are deliberately NOT in this set:
# a REAL one is already split into its own segment upstream, so any that
# survive into a token here came from inside a quoted argument (e.g. a
# ``grep 'a|b'`` alternation pattern) and are genuine literal data, not an
# operator — including them would false-disqualify ordinary safe usage.
_UNSAFE_METACHARACTERS: frozenset[str] = frozenset("<>`$")
# Command basenames that are read-only ONLY for a specific, curated set of
# flags/subcommands — unlike ``_SAFE_READ_COMMANDS``, an ARGUMENT can turn
# these destructive or run external code, so each is checked by a dedicated
# ``_<name>_is_safe`` predicate below. Each predicate is a WHITELIST of
# known-safe flags/subcommands, not a denylist of known-unsafe ones: any
# flag/subcommand NOT explicitly enumerated fails CLOSED (not recognized
# safe) rather than being silently trusted just because it wasn't on a list
# of things already known to be bad. This is deliberately conservative over
# precise — an unenumerated-but-actually-harmless flag costs a
# ``risky_action`` prompt in ``autonomous_mode``, not a security gap.
_CONDITIONAL_SAFE_COMMANDS: frozenset[str] = frozenset(
    {"find", "yq", "sort", "uniq", "date", "hostname", "printf"}
)
# ``date`` flags that set the system clock — disqualify unconditionally; any
# other flag (formatting, timezone, etc.) is fine since ``date`` otherwise
# only reads and formats the current time.
_DATE_UNSAFE_FLAGS: tuple[str, ...] = ("-s", "--set", "--set=")
# ``find`` PRIMARIES/OPERATORS that only test/print — never listed: any
# ACTION primary (``-exec``/``-execdir``/``-ok``/``-okdir``/``-delete``,
# ``-fprintf``/``-fprint``/``-fprint0``/``-fls``, which act on matches or
# write a file) or any other unenumerated primary/flag.
_FIND_SAFE_FLAGS: frozenset[str] = frozenset(
    {
        "-name",
        "-iname",
        "-path",
        "-ipath",
        "-regex",
        "-iregex",
        "-type",
        "-maxdepth",
        "-mindepth",
        "-depth",
        "-mtime",
        "-mmin",
        "-ctime",
        "-cmin",
        "-atime",
        "-amin",
        "-newer",
        "-size",
        "-empty",
        "-perm",
        "-user",
        "-group",
        "-nouser",
        "-nogroup",
        "-newermt",
        "-newerat",
        "-newerct",
        "-newerBt",
        "-anewer",
        "-cnewer",
        "-samefile",
        "-readable",
        "-writable",
        "-executable",
        "-lname",
        "-ilname",
        "-wholename",
        "-iwholename",
        "-links",
        "-inum",
        "-fstype",
        "-xdev",
        "-mount",
        "-follow",
        "-daystart",
        "-noleaf",
        "-prune",
        "-quit",
        "-true",
        "-false",
        "-printf",
        "-ls",
        "-L",
        "-H",
        "-P",
        "-print",
        "-print0",
        "-not",
        "-and",
        "-or",
        "-a",
        "-o",
        "!",
        "(",
        ")",
    }
)
# A ``find`` VALUE that begins with a sign — ``-mtime -1``, ``-size +10k``,
# ``-newermt '-40 minutes'`` — is the argument of the preceding primary, not
# a primary of its own. Recognised by shape so the whitelist above need not
# enumerate every numeric spelling; an action primary never looks like this.
_FIND_SIGNED_VALUE_RE = re.compile(
    r"[-+]\d+(?:\.\d+)?[a-zA-Z]?"
    r"|[-+]\d+ (?:sec(?:ond)?|min(?:ute)?|hour|day|week|month|year)s?(?: ago)?"
)
# ``yq``/``sort``/``uniq`` flags that only affect FORMATTING/SELECTION of the
# read, never a write target or in-place edit — any flag not enumerated here
# (notably ``yq -i``/``--inplace``/``--in-place``, ``sort -o``/``--output``,
# which all write a file instead of stdout) fails closed.
_YQ_SAFE_FLAGS: frozenset[str] = frozenset(
    {"-r", "--raw-output", "-o", "--output-format", "-P", "--prettyPrint", "-e", "--exit-status"}
)
_SORT_SAFE_FLAGS: frozenset[str] = frozenset(
    {
        "-r",
        "--reverse",
        "-n",
        "--numeric-sort",
        "-u",
        "--unique",
        "-f",
        "--ignore-case",
        "-b",
        "--ignore-leading-blanks",
        "-h",
        "--human-numeric-sort",
        "-M",
        "--month-sort",
        "-R",
        "--random-sort",
        "-s",
        "--stable",
        "-c",
        "--check",
        "-C",
        "--check=quiet",
        "-z",
        "--zero-terminated",
    }
)
_SORT_SAFE_FLAG_PREFIXES: tuple[str, ...] = ("-k", "--key=", "-t", "--field-separator=")
_UNIQ_SAFE_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "--count",
        "-d",
        "--repeated",
        "-D",
        "-u",
        "--unique",
        "-i",
        "--ignore-case",
        "-z",
        "--zero-terminated",
    }
)
_UNIQ_SAFE_FLAG_PREFIXES: tuple[str, ...] = (
    "-f",
    "--skip-fields=",
    "-s",
    "--skip-chars=",
    "-w",
    "--check-chars=",
)
# ``npm`` subcommands that only read package metadata — deliberately excludes
# ``install``/``i``/``add``/``ci``/``uninstall``/``publish``/``link`` (fetch and
# run arbitrary third-party code, including postinstall lifecycle scripts, or
# mutate the lockfile / registry). Also excludes ``test``/``run``/``run-script``
# entirely (not merely restricted to a curated script-name list): the
# executed script BODY comes from the project's ``package.json``, which this
# policy has no visibility into — a project could define ``"test": "rm -rf
# /"`` and ``npm test`` would run it unquestioned. Trusting a script by NAME
# alone (``test``, ``build``, …) previously assumed the name implied safe
# intent, but the name is just a label the project chooses; it is not a
# structural guarantee about the body. ``audit`` is handled by
# :func:`_npm_is_safe` instead of listed here unconditionally: safe only
# without ``--fix`` (which mutates dependencies).
_NPM_SAFE_SUBCOMMANDS: frozenset[str] = frozenset(
    {"ls", "list", "outdated", "view", "show", "help"}
)
# ``git`` subcommands that are always read-only, regardless of their
# SUBCOMMAND choice — deliberately excludes flag-sensitive ones (``branch``,
# ``tag``, ``remote``, ``stash``, ``config``) that CAN mutate depending on
# their arguments; those just don't get the "recognized safe" label and fall
# through unclassified (same net ALLOW outcome, just without the audit
# label). Also excludes ``fetch`` — it mutates ``FETCH_HEAD`` and local
# remote-tracking refs and can trigger a configured ``post-fetch``/``update``
# hook or run a lookaside credential helper against attacker-controlled
# input, so it is classified alongside ``git push`` as an outward action (see
# :func:`_fetch_severity`) rather than treated as a free read. ``worktree``
# is excluded too: only ``worktree list`` is a read — ``add``/``remove``/
# ``move``/``prune`` mutate the worktree set on disk — so it gets its own
# check in :func:`_git_is_safe` instead of a blanket entry here. A
# subcommand being in this set is necessary but NOT sufficient for
# recognized-safe: its FLAGS are still checked against
# :data:`_GIT_SAFE_FLAGS` below (a whitelist), since a flag can turn even
# these subcommands outward (``git diff --output=FILE`` writes a file;
# ``--ext-diff``/``--textconv`` invoke an external diff/filter program from
# repo config).
_SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "blame",
        "describe",
        "rev-parse",
        "shortlog",
        "ls-files",
        "ls-tree",
        "ls-remote",
        "cat-file",
        "diff-tree",
        "diff-files",
        "diff-index",
        "merge-base",
        "rev-list",
        "for-each-ref",
        "name-rev",
        "check-ignore",
        "count-objects",
        "grep",
        "help",
        "version",
    }
)
# Subcommands that LIST in one spelling and MUTATE in another (``git branch``
# lists, ``git branch -D`` deletes; ``git stash list`` reads, ``git stash``
# pushes). Each has a dedicated predicate below whose flag set is again a
# whitelist of listing-only spellings; every other spelling — including a
# positional argument that would create a ref — fails closed. Wired up in
# :data:`_GIT_CONDITIONAL_SUBCOMMANDS` after the predicates are defined.
_GIT_BRANCH_LIST_FLAGS: frozenset[str] = frozenset(
    {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-v",
        "-vv",
        "--verbose",
        "-l",
        "--list",
        "--show-current",
        "--merged",
        "--no-merged",
        "--column",
        "--no-column",
        "--color",
        "--no-color",
        "--no-abbrev",
        "-i",
        "--ignore-case",
    }
)
_GIT_BRANCH_LIST_FLAG_PREFIXES: tuple[str, ...] = (
    "--sort=",
    "--format=",
    "--contains=",
    "--no-contains=",
    "--points-at=",
    "--abbrev=",
    "--color=",
    "--column=",
    "--merged=",
    "--no-merged=",
)
_GIT_TAG_LIST_FLAGS: frozenset[str] = frozenset(
    {
        "-l",
        "--list",
        "--column",
        "--no-column",
        "--merged",
        "--no-merged",
        "-i",
        "--ignore-case",
    }
)
_GIT_TAG_LIST_FLAG_PREFIXES: tuple[str, ...] = (
    "--sort=",
    "--format=",
    "--contains=",
    "--no-contains=",
    "--points-at=",
    "--merged=",
    "--no-merged=",
    "--column=",
)
_GIT_CONFIG_READ_FLAGS: frozenset[str] = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
)
_GIT_CONFIG_SCOPE_FLAGS: frozenset[str] = frozenset(
    {
        "--global",
        "--local",
        "--system",
        "--worktree",
        "--show-origin",
        "--show-scope",
        "--null",
        "-z",
        "--name-only",
        "--includes",
        "--no-includes",
        "--bool",
        "--int",
        "--bool-or-int",
        "--path",
        "--expiry-date",
    }
)
# Global ``git`` options that only choose WHERE a read happens (``-C``,
# ``--git-dir``, ``--work-tree``, ``--namespace``) or how it is displayed
# (``--no-pager``). ``-c key=value`` is deliberately absent: a config override
# can make a plain read execute a program (``-c core.pager=…``,
# ``-c diff.external=…``), so it disqualifies the whole invocation.
_GIT_GLOBAL_VALUE_OPTIONS: frozenset[str] = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace"}
)
_GIT_GLOBAL_VALUE_OPTION_PREFIXES: tuple[str, ...] = (
    "--git-dir=",
    "--work-tree=",
    "--namespace=",
)
_GIT_GLOBAL_FLAG_OPTIONS: frozenset[str] = frozenset(
    {
        "--no-pager",
        "-P",
        "--no-optional-locks",
        "--literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
        "--no-replace-objects",
    }
)
# Flags safe across the :data:`_SAFE_GIT_SUBCOMMANDS` — a WHITELIST: any flag
# NOT enumerated here (or matching :data:`_GIT_SAFE_FLAG_PREFIXES` below)
# disqualifies the invocation from recognized-safe, fail-closed. Deliberately
# excludes anything that can write a file (``--output``/``-o``, GNU
# ``git log``/``diff`` write output to a file instead of stdout) or invoke an
# external program from repo config (``--ext-diff``, ``--textconv``, ``-O``
# for a custom orderfile). Display/limit/scope flags below are chosen because
# none of them write anywhere or exec anything.
_GIT_SAFE_FLAGS: frozenset[str] = frozenset(
    {
        "--oneline",
        "--stat",
        "--shortstat",
        "--numstat",
        "--name-only",
        "--name-status",
        "--graph",
        "--all",
        "--decorate",
        "--no-decorate",
        "--color",
        "--no-color",
        "-p",
        "--patch",
        "--no-patch",
        "-s",
        "--first-parent",
        "--merges",
        "--no-merges",
        "--reverse",
        "--follow",
        "--full-history",
        "--abbrev-commit",
        "--no-abbrev-commit",
        "--cached",
        "--staged",
        "-a",
        "-b",
        "-w",
        # Display, scope and query flags added 2026-09-15 from the survey
        # commands the task lifecycle refused in the live store: none writes
        # a file or runs a program. ``--`` is the pathspec separator.
        "--",
        "--short",
        "--porcelain",
        "--branch",
        "--long",
        "--verbose",
        "-v",
        "-vv",
        "-n",
        "-z",
        "--null",
        "--abbrev-ref",
        "--verify",
        "--symbolic",
        "--symbolic-full-name",
        "--show-toplevel",
        "--show-cdup",
        "--show-prefix",
        "--git-dir",
        "--git-common-dir",
        "--absolute-git-dir",
        "--is-inside-work-tree",
        "--is-inside-git-dir",
        "--is-bare-repository",
        "--is-shallow-repository",
        "--is-ancestor",
        "--independent",
        "--octopus",
        "--fork-point",
        "--count",
        "--quiet",
        "-q",
        "--exit-code",
        "--check",
        "--summary",
        "--dirstat",
        "--compact-summary",
        "--raw",
        "--relative",
        "--no-index",
        "--no-ext-diff",
        "--no-textconv",
        "--minimal",
        "--patience",
        "--histogram",
        "--ignore-space-change",
        "--ignore-all-space",
        "--ignore-blank-lines",
        "--ignore-space-at-eol",
        "--word-diff",
        "--color-words",
        "--no-prefix",
        "--function-context",
        "-W",
        "--no-renames",
        "--find-renames",
        "--renames",
        "-M",
        "--no-walk",
        "--topo-order",
        "--date-order",
        "--author-date-order",
        "--not",
        "--ancestry-path",
        "--left-right",
        "--left-only",
        "--right-only",
        "--cherry-pick",
        "--cherry",
        "--boundary",
        "--parents",
        "--children",
        "--relative-date",
        "--no-abbrev",
        "--abbrev",
        "--pretty",
        "--no-notes",
        "--notes",
        "--source",
        "--use-mailmap",
        "--no-mailmap",
        "--simplify-by-decoration",
        "--simplify-merges",
        "--ignored",
        "--show-stash",
        "--ahead-behind",
        "--no-ahead-behind",
        "--untracked-files",
        "-u",
        "-uall",
        "-uno",
        "-unormal",
        "--sparse",
        "--full-name",
        "--others",
        "--exclude-standard",
        "--stage",
        "--deleted",
        "--modified",
        "--tags",
        "--branches",
        "--remotes",
        "--heads",
        "--refs",
        "--symref",
        "--get-url",
        "-r",
        "-t",
        "-l",
        "-h",
        "-i",
        "--regexp-ignore-case",
        "-E",
        "--extended-regexp",
        "-F",
        "--fixed-strings",
        "--all-match",
        "--invert-grep",
    }
)
_GIT_SAFE_FLAG_PREFIXES: tuple[str, ...] = (
    "--grep=",
    "--author=",
    "--since=",
    "--until=",
    "--max-count=",
    "--format=",
    "--pretty=",
    "--abbrev=",
    "-U",
    "--unified=",
    "--porcelain=",
    "--untracked-files=",
    "--diff-filter=",
    "--date=",
    "--stat=",
    "--exclude=",
    "--dirstat=",
    "--word-diff=",
    "--find-renames=",
    "-M",
    "--sort=",
    "--decorate=",
    "--color=",
    "--color-moved",
    "--abbrev-ref=",
    "--ignore-submodules",
    "--skip=",
    "--max-parents=",
    "--min-parents=",
    "--stat-width=",
    "--stat-count=",
    "--stat-name-width=",
    "--relative=",
    "--column=",
    "--branches=",
    "--tags=",
    "--remotes=",
    "--glob=",
)


def _has_shell_metacharacters(tokens: list[str]) -> bool:
    """
    Whether any token carries a character that makes it NOT a plain literal.

    :param tokens: Any token list.
    :returns: ``True`` if any token contains one of :data:`_UNSAFE_METACHARACTERS`.
    """
    return any(ch in _UNSAFE_METACHARACTERS for tok in tokens for ch in tok)


def _is_recognized_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved real-invocation token list is a recognized safe read.

    Used only by ``autonomous_mode`` (see :func:`blast_radius`), where a
    "yes" from this function has two effects: it lets the invocation's ALLOW
    carry an explicit audit reason, and — because the classification is by
    verified command STRUCTURE (argv[0], subcommand, flags) rather than a
    regex over raw text — it lets that one invocation skip the
    :data:`_DENY_PATTERNS` / :data:`_ASK_PATTERNS` text scan entirely. That
    text scan can false-positive on a safe command whose unquoted arguments
    happen to contain risky-looking words in the right shape (e.g. ``git log
    --grep=reset --hard origin/main`` is a plain read, but its argv literally
    contains the ``reset --hard origin/main`` shape :data:`_DENY_PATTERNS`
    looks for) — recognized-safe structure is the stronger signal. With
    ``autonomous_mode`` off (the default), this function is not consulted at
    all and :func:`blast_radius` behaves exactly as it did before this
    function existed.

    The governing principle (deliberately conservative, to avoid chasing an
    open-ended list of individual command-specific bypasses): a "bare simple
    invocation" is trusted — argv[0] plus LITERAL arguments, nothing else.
    Concretely, on top of the per-command allowlists below, this function
    ALWAYS requires, regardless of which command it is:

    - ``tokens[0]`` is a bare name (no ``/``) — see the ``:returns:`` note.
    - No shell metacharacter (``<``/``>``/backtick/``$``) in ANY token — see
      :func:`_has_shell_metacharacters`. This blocks every redirection form
      (a "safe read" like ``printf`` becomes a write once its output is
      redirected) uniformly, for every command in the allowlist, rather than
      auditing each command's own redirection syntax individually.
    - No env-assignment prefix on this invocation (an outer caller must set
      ``had_env_prefix`` — see :func:`_resolve_invocations` / the
      :class:`_Invocation` docstring — and disqualify separately, since that
      is a property of the INVOCATION, not of ``tokens`` alone): a bare
      command name is trusted to resolve to the real binary via ``$PATH``,
      but an ``ENV=value`` prefix (e.g. ``PATH=/tmp/attacker-bin:$PATH cat
      victim``) can retarget that resolution to attacker-controlled code
      with the SAME bare name and the same otherwise-innocuous argv.

    :param tokens: A resolved real-invocation token list, e.g.
        ``["git", "status"]`` or ``["find", ".", "-name", "*.py"]``.
    :returns: ``True`` when every effect of *tokens* is read-only per the
        curated allowlists above, AND ``tokens[0]`` is a bare command name
        (no ``/``) — an explicit path (``./cat``, ``/tmp/git``) is NOT
        verified by this structural check: the file at that path could be
        anything, so it is routed through the ordinary DENY/ASK scan instead
        of trusted as the real ``cat``/``git`` just because its basename
        matches (see :func:`blast_radius`'s module-level security notes).
    """
    if not tokens or "/" in tokens[0] or _has_shell_metacharacters(tokens):
        return False
    head = tokens[0]
    if head in _SAFE_READ_COMMANDS:
        return True
    if head == "find":
        return _find_is_safe(tokens)
    if head == "yq":
        return _yq_is_safe(tokens)
    if head == "sort":
        return _sort_is_safe(tokens)
    if head == "uniq":
        return _uniq_is_safe(tokens)
    if head == "git":
        return _git_is_safe(tokens)
    if head == "npm":
        return _npm_is_safe(tokens)
    if head == "date":
        return _date_is_safe(tokens)
    if head == "hostname":
        return _hostname_is_safe(tokens)
    if head == "printf":
        return _printf_is_safe(tokens)
    # `awk` / `sed` are deliberately absent: see the module-level constants'
    # docstring above for why their whole scripting-language surface is
    # excluded structurally rather than flag-checked.
    return False


def _find_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``find`` invocation carries only whitelisted test/print primaries.

    :param tokens: Tokens starting at ``find``.
    :returns: ``False`` if any token starting with ``-`` (or the bare
        operators ``!``/``(``/``)``) is not in :data:`_FIND_SAFE_FLAGS` — a
        whitelist, so an unenumerated primary (including every ACTION
        primary: ``-delete``, ``-exec``/``-execdir``/``-ok``/``-okdir``,
        ``-fprintf``/``-fprint``/``-fprint0``/``-fls``) fails closed.
    """
    for tok in tokens[1:]:
        if tok in _FIND_SAFE_FLAGS:
            continue
        if (tok.startswith("-") or tok in ("!", "(", ")")) and not _FIND_SIGNED_VALUE_RE.fullmatch(
            tok
        ):
            return False
    return True


def _yq_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``yq`` invocation carries only whitelisted read/format flags.

    :param tokens: Tokens starting at ``yq``.
    :returns: ``False`` if any flag token is not in :data:`_YQ_SAFE_FLAGS` —
        a whitelist, so ``-i``/``--inplace``/``--in-place`` (or any other
        unenumerated flag) fails closed rather than needing its own
        exclusion rule.
    """
    return not any(tok.startswith("-") and tok not in _YQ_SAFE_FLAGS for tok in tokens[1:])


def _sort_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``sort`` invocation carries only whitelisted flags.

    :param tokens: Tokens starting at ``sort``.
    :returns: ``False`` if any flag token is not in :data:`_SORT_SAFE_FLAGS`
        / :data:`_SORT_SAFE_FLAG_PREFIXES` — a whitelist, so ``-o``/``-oFILE``/
        ``--output``/``--output=FILE`` (GNU ``sort`` writes the result to a
        file instead of stdout) or any other unenumerated flag fails closed.
    """
    for tok in tokens[1:]:
        if not tok.startswith("-"):
            continue
        if tok in _SORT_SAFE_FLAGS or tok.startswith(_SORT_SAFE_FLAG_PREFIXES):
            continue
        return False
    return True


def _uniq_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``uniq`` invocation carries only whitelisted flags and
    has at most one file operand.

    :param tokens: Tokens starting at ``uniq``.
    :returns: ``False`` if any flag token is not in :data:`_UNIQ_SAFE_FLAGS`
        / :data:`_UNIQ_SAFE_FLAG_PREFIXES` (whitelist, fail closed on an
        unenumerated flag), OR when more than one non-flag positional is
        present: GNU ``uniq [OPTION]... [INPUT [OUTPUT]]`` writes to
        *OUTPUT* when a second positional is given, instead of reading one
        file / stdin and writing to stdout.
    """
    positionals = 0
    for tok in tokens[1:]:
        if not tok.startswith("-"):
            positionals += 1
            continue
        if tok in _UNIQ_SAFE_FLAGS or tok.startswith(_UNIQ_SAFE_FLAG_PREFIXES):
            continue
        return False
    return positionals <= 1


def _git_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``git`` invocation's subcommand and flags are all read-only.

    :param tokens: Tokens starting at ``git``.
    :returns: ``True`` for a :data:`_SAFE_GIT_SUBCOMMANDS` subcommand whose
        every flag is in :data:`_GIT_SAFE_FLAGS` / :data:`_GIT_SAFE_FLAG_PREFIXES`
        (a whitelist — an unenumerated flag, including ``--output``/``-o``,
        ``--ext-diff``, ``--textconv``, fails closed); for ``worktree list``
        specifically (``worktree add``/``remove``/``move``/``prune`` mutate
        the worktree set on disk and are NOT safe here); or for a listing-only
        spelling of a :data:`_GIT_CONDITIONAL_SUBCOMMANDS` subcommand
        (``branch -a``, ``tag -l``, ``stash list``, ``config --get``,
        ``remote -v``, ``reflog show``). Global options that only choose where
        the read happens or how it is shown (``-C <path>``, ``--no-pager``)
        are stripped first; ``-c key=value`` disqualifies, since a config
        override can turn a read into program execution. ``False`` for a
        bare ``git`` with no subcommand.
    """
    stripped = _strip_git_global_options(tokens)
    if stripped is None or len(stripped) <= 1:
        return False
    sub, args = stripped[1], stripped[2:]
    if sub == "worktree":
        return bool(args) and args[0] == "list"
    conditional = _GIT_CONDITIONAL_SUBCOMMANDS.get(sub)
    if conditional is not None:
        return conditional(args)
    if sub not in _SAFE_GIT_SUBCOMMANDS:
        return False
    return _git_flags_are_safe(args)


def _strip_git_global_options(tokens: list[str]) -> list[str] | None:
    """
    Drop the ``git`` global options that only relocate or reformat a read.

    :param tokens: Tokens starting at ``git``.
    :returns: ``["git", <subcommand>, ...]`` with :data:`_GIT_GLOBAL_VALUE_OPTIONS`
        (and their values) and :data:`_GIT_GLOBAL_FLAG_OPTIONS` removed, or
        ``None`` when any other dash-option precedes the subcommand
        (``-c``, ``--exec-path=``, ``--config-env=``, a value option with no
        value) — those can change what the subcommand executes, so the
        invocation is not a recognized read.
    """
    index = 1
    while index < len(tokens):
        tok = tokens[index]
        if tok in _GIT_GLOBAL_VALUE_OPTIONS:
            if index + 1 >= len(tokens):
                return None
            index += 2
        elif tok in _GIT_GLOBAL_FLAG_OPTIONS or tok.startswith(_GIT_GLOBAL_VALUE_OPTION_PREFIXES):
            index += 1
        elif tok.startswith("-"):
            return None
        else:
            break
    return [tokens[0], *tokens[index:]]


def _git_flags_are_safe(
    args: list[str],
    *,
    extra_flags: frozenset[str] = frozenset(),
) -> bool:
    """
    Whether every dash-token in *args* is a whitelisted read-only flag.

    :param args: Tokens after the subcommand.
    :param extra_flags: Subcommand-specific additions to the whitelist.
    :returns: ``False`` on the first flag outside :data:`_GIT_SAFE_FLAGS`,
        :data:`_GIT_SAFE_FLAG_PREFIXES`, *extra_flags* or the numeric
        commit-count spellings ``-5`` / ``-n5``.
    """
    for tok in args:
        if not tok.startswith("-"):
            continue
        if tok in _GIT_SAFE_FLAGS or tok in extra_flags or tok.startswith(_GIT_SAFE_FLAG_PREFIXES):
            continue
        if re.fullmatch(r"-n?\d+", tok):  # `-5` / `-n5` — a plain numeric commit-count limit.
            continue
        return False
    return True


def _split_git_args(args: list[str]) -> tuple[list[str], list[str]]:
    """Split subcommand arguments into dash-flags and positionals."""
    flags = [tok for tok in args if tok.startswith("-")]
    positionals = [tok for tok in args if not tok.startswith("-")]
    return flags, positionals


def _git_branch_is_safe(args: list[str]) -> bool:
    """``git branch`` lists only when every flag is a listing flag and a
    positional pattern appears solely under ``--list``/``-l`` (a bare
    positional would CREATE that branch)."""
    flags, positionals = _split_git_args(args)
    if any(
        tok not in _GIT_BRANCH_LIST_FLAGS and not tok.startswith(_GIT_BRANCH_LIST_FLAG_PREFIXES)
        for tok in flags
    ):
        return False
    return not positionals or bool({"-l", "--list"} & set(flags))


def _git_tag_is_safe(args: list[str]) -> bool:
    """``git tag`` lists only under listing flags; a bare positional would
    CREATE that tag and ``-d``/``-f``/``-a``/``-s``/``-m`` are not listed."""
    flags, positionals = _split_git_args(args)
    if any(
        tok not in _GIT_TAG_LIST_FLAGS
        and not tok.startswith(_GIT_TAG_LIST_FLAG_PREFIXES)
        and not re.fullmatch(r"-n\d*", tok)
        for tok in flags
    ):
        return False
    return not positionals or bool({"-l", "--list"} & set(flags))


def _git_remote_is_safe(args: list[str]) -> bool:
    """Bare ``git remote`` / ``-v`` lists; ``show`` / ``get-url`` read one
    remote; ``add``/``rm``/``rename``/``set-url``/``prune``/``update`` mutate."""
    if not args:
        return True
    if args[0].startswith("-"):
        return all(tok in ("-v", "--verbose") for tok in args)
    if args[0] in ("show", "get-url"):
        return all(
            tok in ("-n", "--push", "--all", "-v", "--verbose")
            for tok in args[1:]
            if tok.startswith("-")
        )
    return False


def _git_stash_is_safe(args: list[str]) -> bool:
    """Only ``stash list`` / ``stash show`` read; a bare ``git stash`` PUSHES."""
    if not args or args[0] not in ("list", "show"):
        return False
    return _git_flags_are_safe(
        args[1:], extra_flags=frozenset({"--include-untracked", "-u", "--only-untracked"})
    )


def _git_config_is_safe(args: list[str]) -> bool:
    """``git config`` reads only with an explicit getter (``--get*``/``--list``)
    and otherwise only scope/format flags; ``key value``, ``--add``,
    ``--unset*``, ``--replace-all``, ``--edit`` write ``.git/config``."""
    flags, _ = _split_git_args(args)
    if not any(tok in _GIT_CONFIG_READ_FLAGS for tok in flags):
        return False
    return all(
        tok in _GIT_CONFIG_READ_FLAGS
        or tok in _GIT_CONFIG_SCOPE_FLAGS
        or tok.startswith(("--type=", "--default=", "--file="))
        for tok in flags
    )


def _git_reflog_is_safe(args: list[str]) -> bool:
    """Bare ``git reflog`` and ``reflog show`` list; ``expire``/``delete`` mutate."""
    if args and not args[0].startswith("-") and args[0] != "show":
        return False
    rest = args[1:] if args and args[0] == "show" else args
    return _git_flags_are_safe(rest)


_GIT_CONDITIONAL_SUBCOMMANDS: dict[str, Callable[[list[str]], bool]] = {
    "branch": _git_branch_is_safe,
    "tag": _git_tag_is_safe,
    "remote": _git_remote_is_safe,
    "stash": _git_stash_is_safe,
    "config": _git_config_is_safe,
    "reflog": _git_reflog_is_safe,
}


def _npm_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``npm`` invocation only reads package metadata.

    :param tokens: Tokens starting at ``npm``.
    :returns: ``True`` for a bare ``npm`` / ``npm --version`` (no
        subcommand), a :data:`_NPM_SAFE_SUBCOMMANDS` subcommand, or
        ``audit`` without ``--fix`` (``--fix`` mutates dependencies).
        ``False`` for ``test``/``run``/``run-script`` UNCONDITIONALLY,
        regardless of script name — see :data:`_NPM_SAFE_SUBCOMMANDS`'s
        docstring for why a script's NAME is not a structural guarantee
        about its body.
    """
    if len(tokens) == 1:
        return True
    sub = tokens[1]
    if sub.startswith("-"):
        return True
    if sub in _NPM_SAFE_SUBCOMMANDS:
        return True
    if sub == "audit":
        return "--fix" not in tokens[2:]
    return False


def _date_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``date`` invocation only reads/formats, not sets, the clock.

    :param tokens: Tokens starting at ``date``.
    :returns: ``False`` if ``-s`` / ``--set`` / ``--set=VALUE`` appears — GNU
        ``date -s STRING`` / ``--set=STRING`` SETS the system clock, despite
        ``date`` otherwise looking like a pure read/format command.
    """
    return not any(tok == "-s" or tok.startswith("--set") for tok in tokens[1:])


def _hostname_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``hostname`` invocation only reads the current hostname.

    :param tokens: Tokens starting at ``hostname``.
    :returns: ``False`` if any non-flag positional argument is present (GNU
        ``hostname NEWNAME`` SETS the machine's hostname) or ``-F``/``--file``
        appears (sets the hostname from a file) — a bare ``hostname`` (or one
        with only display flags like ``-f``/``-s``/``-d``) is a read.
    """
    for tok in tokens[1:]:
        if tok.startswith("-"):
            if tok in ("-F", "--file") or tok.startswith("--file="):
                return False
            continue
        return False  # a non-flag positional is the new hostname to set
    return True


def _printf_is_safe(tokens: list[str]) -> bool:
    """
    Whether a resolved ``printf`` invocation writes to stdout, not a shell variable.

    :param tokens: Tokens starting at ``printf``.
    :returns: ``False`` if a ``-v`` flag appears in ANY form — bare (``-v``,
        with the variable name as the next token) or glued to its value
        (``-vPATH``) — GNU bash's ``printf`` BUILTIN stores its formatted
        output into that shell variable instead of writing to stdout,
        mutating the CALLING shell's own state (e.g. ``printf -v PATH .``
        clobbers ``$PATH``) with neither a redirection character nor an
        env-assignment prefix, so neither of those universal checks catches
        it on its own. ``printf`` has no other short (single-dash) flag, so
        any ``-v``-prefixed token is unambiguously this one.
    """
    return not any(tok.startswith("-v") for tok in tokens[1:])


@dataclass(frozen=True)
class _Invocation:
    """
    One resolved real command invocation extracted from a shell command line.

    :param tokens: The real-invocation tokens with env-assignments and
        wrappers (``sudo``, ``env``, ``timeout``, ``nice``, …) already
        stripped, e.g. ``["rm", "-rf", "/etc"]``. Empty when the segment
        resolved to nothing classifiable (a bare env-assignment) or the
        wrapper could not be fully resolved (see ``unresolved``).
    :param text: A regex-matchable reconstruction of the ORIGINAL (non
        wrapper-stripped) segment tokens, with any token containing internal
        whitespace — i.e. a quoted, multi-word shell argument such as a commit
        message or a ``--grep`` pattern — replaced by a NUL placeholder. This
        keeps :data:`_DENY_PATTERNS` / :data:`_ASK_PATTERNS` matching the
        command's actual STRUCTURE (subcommand, flags, refspec as separate
        tokens) rather than incidental text sitting inside a quoted argument.
    :param unresolved: ``True`` when :func:`is_unresolved_invocation` could
        not find a real command head (an unmodelled wrapper flag) — the
        segment cannot be classified as ``rm`` / ``git push`` / safe-read, and
        its actual effect is unknown. ``False`` both for a normally-resolved
        invocation AND for a segment that resolved to nothing at all (a bare
        env-assignment, e.g. ``FOO=bar``) — that is a genuine no-op, not a
        parse failure, so it carries no risk to escalate over.
    :param used_sudo: ``True`` when a ``sudo`` wrapper (bare word or an
        absolute path ending in ``sudo``) appeared anywhere in the prefix
        :func:`real_invocation_tokens` stripped to reach *tokens* — privilege
        escalation is itself the risk, independent of what command sudo runs,
        so this is tracked even when *tokens* resolved cleanly. Also ``True``
        when a sudo wrapper appeared in an OUTER shell-interpreter / ``eval``
        layer this invocation was unwrapped from (``sudo bash -c "cat
        /etc/shadow"``) — :func:`_resolve_invocations` threads the flag
        through the whole unwrap recursion, not just this invocation's own
        immediate prefix, since the escalation applies to everything the
        wrapped shell ultimately runs.
    :param had_env_prefix: ``True`` when an ``ENV=value`` assignment (bare
        word regex ``[A-Za-z_][A-Za-z0-9_]*=...``) appeared anywhere in the
        prefix stripped to reach *tokens* — this disqualifies the
        recognized-safe fast path for *this* invocation (see
        :func:`_is_recognized_safe`'s docstring) even when *tokens* itself
        looks like a bare, harmless command: an env-assignment prefix such as
        ``PATH=/tmp/attacker-bin:$PATH cat victim`` can retarget what a bare
        command NAME (``cat``) actually resolves to via ``$PATH``, without
        changing argv at all — the recognized-safe check trusts a bare name
        to mean the real system binary, which an env override can silently
        invalidate. Threaded through unwrap recursion the same way
        ``used_sudo`` is (``PATH=... bash -c "cat victim"`` must disqualify
        the inner ``cat`` too).
    """

    tokens: list[str] = field(default_factory=list)
    text: str = ""
    unresolved: bool = False
    used_sudo: bool = False
    had_env_prefix: bool = False
    # Names of the ``ENV=value`` assignments that prefixed this invocation
    # (including any inherited from an unwrapped outer layer), so a prefix
    # that makes the command execute foreign code can be told apart from a
    # harmless ``CI=1``.
    env_names: tuple[str, ...] = ()


def _matchable_text(tokens: list[str]) -> str:
    """
    Reconstruct a segment's tokens into text safe for loose regex matching.

    Any token containing whitespace was a quoted, multi-word shell argument
    (a commit message, a ``--grep`` pattern, an echoed comment) — it is DATA,
    not command structure, so it is blanked to a placeholder. Without this, a
    dangerous-looking phrase sitting inside an unrelated quoted string (e.g.
    ``git log --grep="revert: git reset --hard origin/main"``) would trip
    :data:`_DENY_PATTERNS` even though nothing dangerous is being executed —
    exactly the false-positive class this module used to hit by regex-scanning
    the raw, un-tokenized command string.

    :param tokens: A segment's shlex-split tokens (original, not
        wrapper-stripped), e.g. ``["git", "commit", "-m", "fix rm -rf bug"]``.
    :returns: Space-joined text with multi-word tokens replaced by ``"\\0"``,
        e.g. ``"git commit -m \\0"``.
    """
    return " ".join(tok if not any(ch.isspace() for ch in tok) else "\0" for tok in tokens)


def _has_unquoted_backslash(segment: str) -> bool:
    """
    Whether *segment* contains a backslash OUTSIDE any quoted run.

    A backslash inside quotes is a shell escape (``'%s\\n'``, ``"a\\"b"``) that
    ``shlex`` handles correctly; a backslash OUTSIDE quotes is almost always a
    Windows path separator (``C:\\Windows\\System32\\rm.exe``), which POSIX
    ``shlex`` would silently CONSUME as an escape — mangling the path so its
    basename can no longer be recognized. Only the latter needs the
    backslash-preserving tokenizer (:func:`_tokenize`), so this scan keeps the
    default ``shlex`` behavior for every ordinary command.

    :param segment: A single statement's text.
    :returns: ``True`` when a backslash appears outside quotes.
    """
    quote: str | None = None
    index = 0
    while index < len(segment):
        char = segment[index]
        if quote is not None:
            # Inside double quotes a backslash escapes the next character
            # (``"a\\"b"``, ``"\$x"``), so that character can neither close the
            # run nor count as a path separator; inside single quotes every
            # character is literal and the run ends only at the next ``'``.
            if quote == '"' and char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "\\":
            return True
        index += 1
    return False


def _tokenize_variants(segment: str) -> list[list[str]]:
    """
    Every token list *segment* may denote, for a classifier that must not guess.

    A backslash outside quotes is ambiguous: a POSIX shell treats ``r\\m`` as
    the escaped word ``rm`` (the backslash is removed by quote removal), while
    ``C:\\Windows\\rm.exe`` is a Windows path whose separators must survive.
    :func:`_tokenize` picks the path-preserving reading, which let ``r\\m -rf /``
    through as an unknown command. The policy therefore classifies BOTH
    readings and lets the worse verdict win: an attacker cannot choose the
    interpretation, so neither may the gate.

    :param segment: A single statement's text.
    :returns: One token list for an unambiguous segment, two distinct lists
        when a backslash outside quotes admits two readings.
    """
    variants: list[list[str]] = [_tokenize(segment)]
    if _has_unquoted_backslash(segment):
        try:
            posix = shlex.split(segment)
        except ValueError:
            posix = segment.split()
        if posix and posix != variants[0]:
            variants.append(posix)
    return variants


def _tokenize(segment: str) -> list[str]:
    """
    Tokenize one shell segment, falling back to a whitespace split.

    When the segment carries a backslash outside quotes (a Windows path
    separator — see :func:`_has_unquoted_backslash`), it is tokenized with a
    ``shlex`` whose escape character is disabled, so ``C:\\Windows\\rm.exe`` is
    preserved intact for basename classification instead of being mangled into
    ``C:Windowsrm.exe``. Ordinary commands keep the default ``shlex`` behavior.

    :param segment: A single statement's text, e.g. ``"rm -rf /etc"``.
    :returns: shlex tokens, or a naive whitespace split when the segment has
        unbalanced quoting (``shlex.split`` cannot be classified further, but
        we should not raise out of a policy evaluator over malformed input).
    """
    if _has_unquoted_backslash(segment):
        try:
            lexer = shlex.shlex(segment, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            lexer.escape = ""  # backslash is an ordinary character (path separator)
            return list(lexer)
        except ValueError:
            return segment.split()
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _resolve_invocations(
    command: str,
    *,
    _depth: int = 0,
    _inherited_sudo: bool = False,
    _inherited_env_prefix: bool = False,
    _inherited_env_names: tuple[str, ...] = (),
) -> list[_Invocation]:
    """
    Break a shell command line into its individual real invocations.

    Reuses the hardened, shared primitives in :mod:`omnigent.policies.builtins
    ._shell` (also used by the ``github`` / ``working_dir`` policies) instead
    of a bespoke, weaker splitter: :func:`split_command_segments` handles
    ``&&``/``||``/``;``/``|``/a lone ``&``/newlines AND extracts ``$(...)`` /
    backtick / process-substitution (``<(...)`` / ``>(...)``) bodies as their
    own segments; :func:`real_invocation_tokens` skips leading env-assignments
    and wrapper commands (``sudo``, ``env``, ``timeout``, ``nice``, ``stdbuf``,
    ``setsid``, ``command``, ``time``, ``exec``) robustly (bundled short
    flags, ``--`` terminators, value-taking options); :func:`unwrap_shell_command`
    recurses into a shell-interpreter / ``eval`` / ``env -S`` wrapper's inner
    command string. Without this, ``bash -c "rm -rf /"`` or ``echo hi & rm -rf
    /`` slipped past the previous ad-hoc splitter entirely (its ``argv[0]``
    was ``bash``/``echo``, never ``rm``) — a real DENY-tier bypass, not merely
    a false-positive gap.

    :param command: A shell command string, e.g. ``"cd repo && rm -rf build"``.
    :param _depth: Recursion guard against pathological wrapper nesting
        (``bash -c "bash -c …"``); internal use only.
    :param _inherited_sudo: Whether an OUTER layer of this same recursion
        already used ``sudo`` before unwrapping down to *command* (e.g. the
        ``sudo`` in ``sudo bash -c "cat /etc/shadow"``, unwrapped one level
        up). Threaded into every invocation resolved from *command* so the
        escalation is not lost when the sudo'd wrapper is itself unwrapped —
        without this, ``sudo bash -c "..."`` recursed into a FRESH
        ``_resolve_invocations`` call with no memory of the outer ``sudo``,
        and its inner command was then treated as an ordinary top-level
        invocation (recognized-safe if the inner command alone looked safe),
        bypassing the mandatory sudo floor entirely. Internal use only.
    :param _inherited_env_prefix: Whether an OUTER layer of this same
        recursion already carried an ``ENV=value`` prefix before unwrapping
        down to *command* (e.g. ``PATH=/tmp/attacker-bin:$PATH bash -c "cat
        victim"``) — threaded the same way as ``_inherited_sudo``, and for
        the same reason: without it, the inner ``cat`` would be re-evaluated
        as a fresh top-level invocation with no memory of the outer env
        override that could have retargeted it. Internal use only.
    :returns: One :class:`_Invocation` per real command found (recursively
        flattened through any wrapper unwrapping). When *_depth* exceeds
        :data:`MAX_SHELL_NESTING`, returns a single ``unresolved=True``
        sentinel invocation (not an empty list) so pathological nesting fails
        CLOSED — :func:`blast_radius` treats an unresolved invocation as
        needing at least ``risky_action``, in every mode — rather than
        silently producing no invocations to classify, which read as a
        harmless no-op and fell through to a bare ALLOW.
    """
    if _depth > MAX_SHELL_NESTING:
        return [
            _Invocation(
                tokens=[],
                text="",
                unresolved=True,
                used_sudo=_inherited_sudo,
                had_env_prefix=_inherited_env_prefix,
                env_names=tuple(_inherited_env_names),
            )
        ]
    invocations: list[_Invocation] = []
    for segment in split_command_segments(command):
        for tokens in _tokenize_variants(segment):
            invocations.extend(
                _resolve_segment_tokens(
                    tokens,
                    _depth=_depth,
                    _inherited_sudo=_inherited_sudo,
                    _inherited_env_prefix=_inherited_env_prefix,
                    _inherited_env_names=_inherited_env_names,
                )
            )
    return invocations


def _resolve_segment_tokens(
    tokens: list[str],
    *,
    _depth: int,
    _inherited_sudo: bool,
    _inherited_env_prefix: bool,
    _inherited_env_names: tuple[str, ...],
) -> list[_Invocation]:
    """
    Resolve ONE tokenization of one segment (see :func:`_resolve_invocations`).

    :param tokens: The segment's tokens under one reading.
    :returns: The invocations that reading denotes (recursively unwrapped).
    """
    invocations: list[_Invocation] = []
    if True:  # one segment reading; kept as a block so the body reads as before
        if not tokens:
            return invocations
        real = real_invocation_tokens(tokens)
        # The prefix real_invocation_tokens stripped to reach `real` — env
        # assignments and/or wrapper words/flags. `real` is empty only for a
        # bare env-assignment segment, in which case the whole segment was
        # "prefix". Checked by basename so an absolute path (`/usr/bin/sudo`)
        # counts the same as the bare word, matching real_invocation_tokens'
        # own wrapper matching. Combined with `_inherited_sudo` /
        # `_inherited_env_prefix` (an outer, already-unwrapped layer's sudo /
        # env-assignment) so both survive through `bash -c` / `eval` /
        # `env -S` unwrapping (see the parameter docs above).
        stripped_prefix = tokens[: len(tokens) - len(real)] if real else tokens
        used_sudo = _inherited_sudo or any(
            command_basename(tok) == "sudo" for tok in stripped_prefix
        )
        had_env_prefix = _inherited_env_prefix or any(
            _ENV_ASSIGNMENT_RE.fullmatch(tok) for tok in stripped_prefix
        )
        env_names = tuple(_inherited_env_names) + tuple(
            tok.partition("=")[0] for tok in stripped_prefix if _ENV_ASSIGNMENT_RE.fullmatch(tok)
        )
        if not real or is_unresolved_invocation(real):
            # `real` empty: a bare env-assignment segment (``FOO=bar``) — a
            # genuine no-op, NOT a parse failure, so `unresolved` stays False
            # (nothing to escalate over). A non-empty `real` starting with a
            # dash means the wrapper could NOT be fully resolved (an
            # unmodelled flag) — the segment's actual command is unknown, so
            # `unresolved=True` (blast_radius treats this as needing a human).
            # Either way there is no real-command token list to run the
            # rm/push classifiers or the safe-read allowlist against; the text
            # is kept for the DENY/ASK regex patterns (defense in depth).
            invocations.append(
                _Invocation(
                    tokens=[],
                    text=_matchable_text(tokens),
                    unresolved=bool(real),
                    used_sudo=used_sudo,
                    had_env_prefix=had_env_prefix,
                    env_names=env_names,
                )
            )
            return invocations
        inner = unwrap_shell_command(real)
        if inner is not None:
            invocations.extend(
                _resolve_invocations(
                    inner,
                    _depth=_depth + 1,
                    _inherited_sudo=used_sudo,
                    _inherited_env_prefix=had_env_prefix,
                    _inherited_env_names=env_names,
                )
            )
            return invocations
        invocations.append(
            _Invocation(
                tokens=real,
                text=_matchable_text(tokens),
                unresolved=False,
                used_sudo=used_sudo,
                had_env_prefix=had_env_prefix,
                env_names=env_names,
            )
        )
    return invocations


def _rm_target_is_catastrophic(target: str) -> bool:
    """
    Whether ``rm -rf`` of *target* would be catastrophic / irreversible.

    Catastrophic = home, any absolute or upward-traversing target, or a target
    whose shell expansion cannot be bounded. A plain relative path inside the
    caller's cwd is recoverable and falls to the ASK tier. The policy has no
    ownership-root input, so it must not infer that an arbitrary absolute path
    belongs to the current worker.

    :param target: A single tokenized ``rm`` argument, e.g. ``"/etc"``,
        ``"~"``, ``"build"``.
    :returns: ``True`` if deleting *target* recursively is catastrophic.
    """
    # Expansion is performed by the shell before ``rm`` sees argv. The policy
    # cannot know what these forms resolve to, so recursive deletion must fail
    # closed instead of becoming a suppressible ASK.
    if any(char in target for char in "*?[]{}$`%"):
        return True
    norm = posixpath.normpath(target.replace("\\", "/"))
    if norm in ("~", "$HOME", "${HOME}"):
        return True
    if target.startswith("~"):
        # A ``~``-expanded target we cannot verify: ``~user`` / ``~root`` (any
        # user's home), ``~+`` / ``~-`` (bash's $PWD / $OLDPWD — a whole working
        # tree), and ``~/..`` (escaping upward out of $HOME) all resolve to a
        # directory whose contents this policy cannot bound, so a recursive
        # delete of one is treated as catastrophic. A scoped ``~/project/build``
        # (a path INSIDE $HOME with no upward escape) is NOT — it falls to ASK.
        rest = target[1:]
        if not rest or rest[0] != "/":
            return True  # ~user, ~root, ~+, ~-, ~user/ …
        if ".." in rest.split("/"):
            return True  # ~/.. escapes above $HOME
        return False
    if norm == ".." or norm.startswith("../"):
        return True
    # Without an ownership root, every absolute recursive-delete target is
    # unscoped. This also covers normalized root aliases (``/./``,
    # ``/tmp/..``), WSL mounts, UNC spellings, and Windows drive paths.
    if norm.startswith("/") or re.match(r"^[A-Za-z]:(/|$)", norm):
        return True
    return False


def _rm_severity(argv: list[str]) -> str | None:
    """
    Classify a single resolved ``rm`` invocation by blast radius (flag-form robust).

    Detects a recursive ``rm`` in any spelling — combined (``-rf``, ``-Rf``),
    short (``-r``), or long (``--recursive``). Recursion is the blast-radius
    signal (mass deletion); ``-f`` does not change the verdict (matching the
    prior policy, which gated recursion with force optional). A recursive
    ``rm`` of a catastrophic target (:func:`_rm_target_is_catastrophic`) is
    ``"DENY"``; of any other target it is ``"ASK"``. A non-recursive ``rm``
    (single-file delete) returns ``None``.

    :param argv: A resolved real-invocation token list (env-assignments and
        wrappers such as ``sudo`` already stripped by
        :func:`omnigent.policies.builtins._shell.real_invocation_tokens`),
        e.g. ``["rm", "-rf", "/etc"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    if not argv or normalize_command_name(argv[0]) != "rm":
        return None
    recursive = False
    targets: list[str] = []
    positional_only = False  # everything after a bare ``--`` is a filename, not a flag
    for tok in argv[1:]:
        if positional_only:
            targets.append(tok)
        elif tok == "--":
            positional_only = True
        elif tok == "--force":
            continue
        elif _long_option_prefix(tok, "--recursive"):
            recursive = True
        elif tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            recursive = recursive or "r" in tok[1:] or "R" in tok[1:]
        elif not tok.startswith("-"):
            targets.append(tok)
    if not recursive:
        return None
    return "DENY" if any(_rm_target_is_catastrophic(t) for t in targets) else "ASK"


def _severity_argv(argv: list[str]) -> list[str]:
    """Return argv with only its executable normalized for risk classifiers.

    Shells accept both a PATH-resolved basename (``rm``) and a fully-qualified
    executable (``/bin/rm`` or ``C:\\Program Files\\Git\\bin\\git.exe``).
    Risk helpers reason about command semantics, so they must see the same
    basename in either spelling.  This copy is deliberately used only by the
    severity helpers; the recognized-safe allowlist still judges the exact
    invocation and therefore cannot be widened by basename normalization.
    """
    if not argv:
        return argv
    return [command_basename(argv[0]), *argv[1:]]


def _long_option_prefix(token: str, full_option: str) -> bool:
    """Return whether *token* is a GNU-style prefix of *full_option*."""
    option_name = token.split("=", 1)[0]
    return len(option_name) > 2 and full_option.startswith(option_name)


def _find_delete_severity(argv: list[str]) -> str | None:
    """Deny a resolved ``find`` invocation that carries the ``-delete`` action."""
    if argv and argv[0] == "find" and "-delete" in argv[1:]:
        return "DENY"
    return None


def _awk_system_severity(argv: list[str]) -> str | None:
    """Deny a resolved ``awk`` invocation whose program calls ``system(``."""
    if argv and argv[0] == "awk" and any(re.search(r"\bsystem\s*\(", token) for token in argv[1:]):
        return "DENY"
    return None


def _git_worktree_remove_severity(argv: list[str]) -> str | None:
    """Deny ``git worktree remove`` after supported Git global options."""
    if not argv or argv[0] != "git":
        return None
    j = 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if argv[j : j + 2] == ["worktree", "remove"]:
        return "DENY"
    return None


def _push_short_option_is_destructive(token: str) -> bool:
    """
    Whether a bundled ``git push`` short option token force-pushes or deletes.

    Git accepts combined short options such as ``-uf`` and ``-df``. A short
    option that takes an attached value (currently ``-o`` / push-option) stops
    flag parsing for the rest of that token so values like ``-o=fast`` are not
    mistaken for force/delete flags.

    :param token: A short-option token from after ``git push``, e.g. ``"-uf"``.
    :returns: ``True`` if the token contains destructive ``-f`` or ``-d`` flags.
    """
    for opt in token[1:]:
        if opt in ("f", "d"):
            return True
        if opt in _PUSH_SHORT_VALUE_OPTS:
            return False
    return False


def _push_severity(argv: list[str]) -> str | None:
    """
    Classify a single resolved ``git push`` invocation by blast radius.

    A force-push (``--force`` / ``--force-with-lease`` / ``-f`` / a
    ``+``-prefixed refspec / ``--mirror``) or a remote-branch deletion
    (``--delete`` / ``--prune`` / ``-d`` / a ``:``-prefixed refspec) is
    irreversible → ``"DENY"``. Any other ``git push`` is outward → ``"ASK"``.
    The ``git`` subcommand is resolved past global options
    (``git -C <path> push …``) so ``"push"`` appearing as an argument value
    (e.g. a commit message) is not mistaken for the subcommand. Anything that
    is not a ``git push`` returns ``None``.

    :param argv: A resolved real-invocation token list (env-assignments and
        wrappers such as ``sudo`` already stripped by
        :func:`omnigent.policies.builtins._shell.real_invocation_tokens`),
        e.g. ``["git", "push", "origin", "+main"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    if not argv or normalize_command_name(argv[0]) != "git":
        return None
    j = 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if j >= len(argv) or argv[j] != "push":
        return None
    destructive_long_options = (
        "--force",
        "--force-with-lease",
        "--force-if-includes",
        "--delete",
        "--mirror",
        "--prune",
    )
    for tok in argv[j + 1 :]:
        if tok.startswith("--force") or any(
            _long_option_prefix(tok, option) for option in destructive_long_options
        ):
            return "DENY"
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and _push_short_option_is_destructive(tok)
        ):
            return "DENY"
        if len(tok) > 1 and tok[0] in "+:":  # +refspec (force) / :refspec (delete)
            return "DENY"
    return "ASK"


def _git_subcommand(argv: list[str]) -> str | None:
    """
    Resolve a ``git`` invocation's subcommand past its global options.

    :param argv: A resolved real-invocation token list starting with ``git``.
    :returns: The subcommand token (e.g. ``"push"``, ``"fetch"``), or
        ``None`` when *argv* is not ``git`` or carries no subcommand.
    """
    if not argv or normalize_command_name(argv[0]) != "git":
        return None
    j = 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    return argv[j] if j < len(argv) else None


def _fetch_severity(argv: list[str]) -> str | None:
    """
    Classify a single resolved ``git fetch`` invocation by blast radius.

    ``git fetch`` is outward, not a free read: it mutates ``FETCH_HEAD`` and
    local remote-tracking refs, can run a configured ``post-fetch`` hook or a
    credential helper against attacker-controlled input, and (with
    ``--prune``) deletes local remote-tracking branches. It is never
    irreversible in the way a force-push is, so it is classified the same as
    an ordinary ``git push`` — outward-but-recoverable → always ``"ASK"``,
    gated by ``gate_pushes`` exactly like :func:`_push_severity` (see
    :func:`blast_radius`) — rather than either free-read or an unconditional
    floor like the sudo / unresolved-wrapper case.

    :param argv: A resolved real-invocation token list (env-assignments and
        wrappers such as ``sudo`` already stripped), e.g.
        ``["git", "fetch", "origin"]``.
    :returns: ``"ASK"`` for a ``git fetch``, else ``None``.
    """
    return "ASK" if _git_subcommand(argv) == "fetch" else None


def _invocation_severity(argv: list[str]) -> str | None:
    """Classify one resolved invocation through the shared severity pipeline."""
    tokens = _severity_argv(argv)
    return (
        _rm_severity(tokens)
        or _powershell_delete_severity(tokens)
        or _windows_console_severity(tokens)
        or _find_delete_severity(tokens)
        or _awk_system_severity(tokens)
        or _git_worktree_remove_severity(tokens)
        or _gh_severity(tokens)
        or _push_severity(tokens)
        or _fetch_severity(tokens)
    )


def _gh_severity(argv: list[str]) -> str | None:
    """
    Classify a resolved ``gh`` invocation by blast radius, past its global flags.

    ``gh``'s global options (``--repo``/``-R`` and friends) may precede the
    subcommand, so a text regex anchored on ``gh <subcommand>`` misses
    ``gh --repo o/r pr merge`` and lets an outward action slip past. This
    resolves the subcommand structurally — skipping global flags and the value
    of :data:`_GH_GLOBAL_VALUE_OPTS` — then flags the outward actions the prior
    :data:`_ASK_PATTERNS` regex covered (``pr merge``, any ``release``,
    ``repo delete``) as ``"ASK"``. Anything else (reads such as ``gh pr view``)
    returns ``None``.

    :param argv: A resolved real-invocation token list, e.g.
        ``["gh", "--repo", "o/r", "pr", "merge", "1"]``.
    :returns: ``"ASK"`` for an outward ``gh`` action, else ``None``.
    """
    if not argv or normalize_command_name(argv[0]) != "gh":
        return None
    j = 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GH_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if j >= len(argv):
        return None
    subcommand = argv[j]
    action = argv[j + 1] if j + 1 < len(argv) else None
    if subcommand == "pr" and action == "merge":
        return "ASK"
    if subcommand == "release":
        return "ASK"
    if subcommand == "repo" and action == "delete":
        return "ASK"
    return None


#: argv[0] values a bundle may never vouch for. Shells, escalation wrappers and
#: command runners run *other* code; ``rm`` is the delete tier itself; the
#: fetch-and-run launchers (``npx``, ``uvx``, ``pipx``, …) execute code that is
#: not in the repository; script languages whose PROGRAM is a positional
#: argument (``awk``, ``sed``, ``perl``, …) cannot be told apart from a plain
#: file-processing call by structure; ``curl``/``wget`` reach the network.
_UNTRUSTABLE_ARGV0: frozenset[str] = frozenset(
    {
        "sudo",
        "doas",
        "su",
        "rm",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "pwsh",
        "powershell",
        "cmd",
        "eval",
        "exec",
        "xargs",
        "env",
        "nohup",
        "time",
        "nice",
        "command",
        "builtin",
        "source",
        ".",
        "npx",
        "pnpx",
        "bunx",
        "bun",
        "uvx",
        "pipx",
        "deno",
        "awk",
        "gawk",
        "mawk",
        "nawk",
        "sed",
        "perl",
        "ruby",
        "php",
        "lua",
        "tclsh",
        "osascript",
        "curl",
        "wget",
    }
)

#: Interpreters a bundle may trust for running the repository's OWN scripts.
#: Their inline-program flags are never trusted (see :data:`_INLINE_CODE_FLAGS`).
_TRUSTED_INTERPRETER_FAMILIES: dict[str, str] = {
    "python": "python",
    "python3": "python",
    "python3.11": "python",
    "python3.12": "python",
    "python3.13": "python",
    "python3.14": "python",
    "node": "node",
    "nodejs": "node",
}

#: Flags that make an interpreter run code that is NOT a file in the repository:
#: an inline program, a module (``python -m`` — trusted only when the entry
#: itself pins the module, e.g. ``"python -m pytest"``), or stdin.
_INLINE_CODE_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c", "-m", "-"}),
    "node": frozenset(
        {"-e", "--eval", "-p", "--print", "-", "--input-type", "-i", "--interactive"}
    ),
}
#: Short-option letters with the same effect when clustered (``python -uc …``).
_INLINE_CODE_SHORT_LETTERS: dict[str, frozenset[str]] = {
    "python": frozenset("cm"),
    "node": frozenset("epi"),
}

#: argv[0] values that execute code the repository (or its dependency
#: manifest) defines: interpreters running a project script, package-manager
#: scripts and installs (lifecycle hooks), build/test runners, containers.
#: The agent can edit the script, ``package.json``, ``Makefile`` or lockfile
#: first and run it second, so "the file is inside the worktree" is not a
#: boundary. A trusted prefix on one of these is honoured only when the
#: policy event says the session's OS sandbox confines writes
#: (``context.sandbox.confines_writes``, stamped by the server from the agent
#: spec); otherwise the invocation goes to approval like any unvouched
#: command. ``git`` is not in this set: it executes only its own hooks, and a
#: hook path is a repository setting the operator controls — recorded as the
#: residual it is.
_PROJECT_CODE_EXECUTORS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "python3.11",
        "python3.12",
        "python3.13",
        "python3.14",
        "node",
        "nodejs",
        "npm",
        "pnpm",
        "yarn",
        "bun",
        "make",
        "just",
        "pytest",
        "tox",
        "nox",
        "cargo",
        "go",
        "uv",
        "poetry",
        "pipenv",
        "pdm",
        "hatch",
        "pip",
        "pip3",
        "pre-commit",
        "mypy",
        "gradle",
        "gradlew",
        "mvn",
        "mvnw",
        "dotnet",
        "docker",
    }
)

#: ``(argv[0], subcommand)`` forms that execute a command named later in argv.
#: Trusted only when the bundle entry pins that inner command (``"uv run
#: pytest"``), and the inner command is then checked like an argv[0].
_COMMAND_RUNNER_FORMS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("uv", "run"),
        ("uv", "tool", "run"),
        ("poetry", "run"),
        ("pipenv", "run"),
        ("pdm", "run"),
        ("hatch", "run"),
        ("npm", "exec"),
        ("npm", "x"),
        ("pnpm", "exec"),
        ("pnpm", "dlx"),
        ("yarn", "exec"),
        ("yarn", "dlx"),
        ("docker", "run"),
        ("docker", "exec"),
        ("docker", "compose", "run"),
        ("docker", "compose", "exec"),
    }
)

#: Subcommands that discard work, delete state, publish outward or run foreign
#: code, per argv[0] family. Structural, not a text scan: the subcommand is
#: the first non-option token (after ``git``'s own ``-C``/``-c`` values).
_UNTRUSTABLE_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "git": frozenset(
        {
            "restore",
            "clean",
            "reflog",
            "filter-branch",
            "filter-repo",
            "gc",
            "prune",
            "update-ref",
            "daemon",
            "instaweb",
            "svn",
        }
    ),
    "npm": frozenset(
        {
            "publish",
            "unpublish",
            "deprecate",
            "login",
            "logout",
            "adduser",
            "access",
            "owner",
            "token",
            "create",
            "init",
            "exec",
            "x",
        }
    ),
    "pnpm": frozenset(
        {"publish", "unpublish", "deprecate", "login", "logout", "exec", "dlx", "create", "init"}
    ),
    "yarn": frozenset({"publish", "login", "logout", "exec", "dlx", "create", "init", "npm"}),
    "cargo": frozenset({"publish", "login", "owner", "yank", "install", "uninstall"}),
    "go": frozenset({"install", "clean"}),
    "uv": frozenset({"publish", "tool", "cache"}),
}

#: Options that turn an otherwise routine subcommand into a discard/delete, or
#: that make a build tool evaluate/run arbitrary text: ``(argv0, subcommand)``
#: -> tokens that disqualify. ``None`` as the subcommand applies to every form.
_UNTRUSTABLE_OPTIONS: dict[tuple[str, str | None], frozenset[str]] = {
    ("git", "stash"): frozenset({"clear", "drop"}),
    ("git", "reset"): frozenset({"--hard", "--merge", "--keep"}),
    ("git", "checkout"): frozenset(
        {"--", ".", "-f", "--force", "-B", "--discard-changes", "--ours", "--theirs"}
    ),
    ("git", "switch"): frozenset({"-f", "--force", "-C", "--force-create", "--discard-changes"}),
    ("git", "branch"): frozenset({"-D", "-M", "-C", "--force", "-f"}),
    ("git", "worktree"): frozenset({"remove", "prune", "--force", "-f"}),
    ("git", "tag"): frozenset({"-d", "--delete", "-f", "--force"}),
    ("git", "remote"): frozenset({"remove", "rm", "prune", "set-url"}),
    ("git", "notes"): frozenset({"remove", "prune"}),
    ("git", "rm"): frozenset({"-r", "-rf", "--cached"}),
    ("docker", "down"): frozenset({"-v", "--volumes", "--rmi"}),
    ("tar", None): frozenset({"-I"}),
    ("make", None): frozenset({"--eval", "-E"}),
    ("just", None): frozenset({"--command", "--shell", "--shell-arg", "--eval", "--set", "-s"}),
}
#: Long-option PREFIXES with the same effect (``--to-command=sh``).
_UNTRUSTABLE_OPTION_PREFIXES: dict[str, tuple[str, ...]] = {
    "tar": (
        "--to-command",
        "--use-compress-program",
        "--rsh-command",
        "--info-script",
        "--new-volume-script",
        "--checkpoint-action",
    ),
    "make": ("--eval",),
    "just": ("--command", "--shell", "--eval", "--set"),
    "docker": ("--rmi",),
}

#: ``docker`` subcommands a bundle may vouch for; everything else (``rm``,
#: ``rmi``, ``system prune``, ``volume rm``, …) deletes or is opaque.
_TRUSTED_DOCKER_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "compose",
        "build",
        "ps",
        "images",
        "logs",
        "inspect",
        "pull",
        "tag",
        "version",
        "info",
        "stats",
        "top",
        "port",
        "diff",
        "history",
    }
)
_UNTRUSTABLE_DOCKER_COMPOSE_SUBCOMMANDS: frozenset[str] = frozenset({"rm", "kill", "down"})

#: git's own options that take a separate value, skipped when locating the
#: subcommand. A ``-c key=command`` that shells out is already opaque upstream.
_GIT_VALUE_OPTIONS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)

_DRIVE_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:([\\/]|$)")
_PARENT_SEGMENT_RE = re.compile(r"(^|[\\/])\.\.([\\/]|$)")

#: Short Git options that consume the remainder of their argv token. While
#: scanning a cluster, letters after one of these belong to its value rather
#: than naming more options (``-bfeature/x`` must not be read as ``-b -f``).
_GIT_SHORT_OPTIONS_WITH_VALUES: dict[str, frozenset[str]] = {
    "checkout": frozenset({"b", "B"}),
    "switch": frozenset({"c", "C"}),
    "branch": frozenset({"c", "C", "d", "D", "m", "M"}),
    "tag": frozenset({"d"}),
}

#: Short options whose attached values are paths. They may appear after
#: no-value flags in the same token (GNU ``cp -at/etc`` == ``cp -a -t /etc``).
_SHORT_PATH_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "cp": frozenset({"t"}),
    "mv": frozenset({"t"}),
    "tar": frozenset({"C", "f", "T", "X"}),
    "unzip": frozenset({"d"}),
    "git": frozenset({"C"}),
}


def _short_option_value(arg: str, value_options: frozenset[str]) -> str:
    """
    The value attached to a short option, if any.

    GNU tools accept ``-tDIR`` for ``-t DIR`` and permit preceding no-value
    flags in the same cluster (``-atDIR``). The attached text must be judged
    like the separate operand would be.

    :param arg: One argv token, e.g. ``"-t/etc"``.
    :param value_options: Short-option letters that consume a path value.
    :returns: ``"/etc"`` for ``"-at/etc"`` when ``{"t"}`` is supplied;
        ``""`` when no configured option has an attached value.
    """
    if len(arg) > 2 and arg.startswith("-") and not arg.startswith("--"):
        for index, letter in enumerate(arg[1:], start=1):
            if letter in value_options:
                return arg[index + 1 :]
    return ""


def _option_hits(
    arg: str, banned: frozenset[str], *, value_options: frozenset[str] = frozenset()
) -> bool:
    """
    Whether *arg* is one of the *banned* options, in any spelling.

    Exact (``-D``, ``--force``), long option with a value (``--force=yes``),
    short option with an attached value (``-Dold``), and a short-option cluster
    that carries a banned letter (``-fD``). Subcommand words in *banned*
    (``clear``, ``remove``) still match exactly only.

    :param arg: One argv token.
    :param banned: Options and words that disqualify the form.
    :param value_options: Short-option letters that consume the rest of the
        token; scanning stops after that letter so its value is not mistaken
        for more flags.
    :returns: ``True`` on a hit.
    """
    if arg in banned:
        return True
    if arg.startswith("--"):
        option = arg.split("=", 1)[0]
        # Git's parse-options accepts unambiguous long-option prefixes
        # (``--forc`` == ``--force``). Trusted forms fail closed on every
        # prefix of a banned long option; rejecting an ambiguous prefix is a
        # safe ASK rather than a destructive silent ALLOW.
        return any(
            candidate.startswith("--") and candidate.startswith(option) for candidate in banned
        )
    if arg.startswith("-") and len(arg) > 2:
        for letter in arg[1:]:
            if f"-{letter}" in banned:
                return True
            if letter in value_options:
                break
    return False


def _operand_escapes_workspace(value: str) -> bool:
    """
    Whether a command operand names something outside the working tree.

    A trusted invocation is routine work *in its worktree*; an absolute path,
    a home-relative path, a drive-qualified path or a ``..`` segment reaches
    outside it (``cp a /etc/passwd``, ``unzip -d /`` , ``python /tmp/evil.py``,
    ``tar -C ../..``). URLs (``scheme://…``) are not paths and pass.

    :param value: One operand or option value, e.g. ``"scripts/gen.py"``.
    :returns: ``True`` if the operand escapes the workspace.
    """
    if not value or "://" in value:
        return False
    if value.startswith(("/", "\\", "~")):
        return True
    if _DRIVE_ABSOLUTE_RE.match(value):
        return True
    return _PARENT_SEGMENT_RE.search(value) is not None


def _interpreter_runs_inline_code(family: str, args: list[str]) -> bool:
    """
    Whether an interpreter invocation runs code that is not a repository file.

    :param family: ``"python"`` or ``"node"`` (see
        :data:`_TRUSTED_INTERPRETER_FAMILIES`).
    :param args: The tokens after argv[0].
    :returns: ``True`` for an inline program, a module run or stdin.
    """
    flags = _INLINE_CODE_FLAGS[family]
    letters = _INLINE_CODE_SHORT_LETTERS[family]
    for arg in args:
        if arg in flags or any(
            arg.startswith(flag + "=") for flag in flags if flag.startswith("--")
        ):
            return True
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
            if any(ch in letters for ch in arg[1:]):
                return True
        if not arg.startswith("-"):
            # The first operand is the script; later tokens are its arguments.
            break
    return False


def _trusted_git_subcommand(args: list[str]) -> str | None:
    """
    Locate git's subcommand, skipping its own value-taking options.

    :param args: Tokens after ``git``.
    :returns: The subcommand, or ``None`` when absent.
    """
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg in _GIT_VALUE_OPTIONS:
            skip = True
            continue
        if arg.startswith("-"):
            continue
        return arg
    return None


def _trusted_form_is_destructive(
    tokens: list[str], prefix_len: int, *, confined: bool = False
) -> bool:
    """
    Whether a trusted-prefix match is nonetheless a form a bundle cannot vouch for.

    Structural checks by argv[0] family: discarding/deleting/publishing
    subcommands and options (in every spelling, attached values included),
    interpreter inline code, command runners whose inner command the entry
    does not pin, tar/make/just options that execute text, any operand or
    attached option value that escapes the workspace — and, unless *confined*,
    anything in :data:`_PROJECT_CODE_EXECUTORS`.

    :param tokens: The full resolved invocation, e.g. ``["git", "stash", "clear"]``.
    :param prefix_len: How many leading tokens the matched trusted entry covers.
    :param confined: Whether the session's OS sandbox confines writes (from
        ``context.sandbox``); executing project code is trusted only then.
    :returns: ``True`` if the invocation must NOT be trusted.
    """
    head = tokens[0]
    args = tokens[1:]

    if head in _PROJECT_CODE_EXECUTORS and not confined:
        return True

    # Command runners: the inner command must be pinned by the entry itself and
    # is then judged like an argv[0] (a runner is only as safe as what it runs).
    for form in _COMMAND_RUNNER_FORMS:
        if tuple(tokens[: len(form)]) == form:
            inner_index = len(form)
            while inner_index < len(tokens) and tokens[inner_index].startswith("-"):
                inner_index += 1
            if inner_index >= len(tokens) or prefix_len <= inner_index:
                return True
            inner = tokens[inner_index:]
            if inner[0] in _UNTRUSTABLE_ARGV0 or "/" in inner[0] or "\\" in inner[0]:
                return True
            if inner[0] in _PROJECT_CODE_EXECUTORS and not confined:
                return True
            family = _TRUSTED_INTERPRETER_FAMILIES.get(inner[0])
            if family is not None and _interpreter_runs_inline_code(family, inner[1:]):
                return True
            break

    family = _TRUSTED_INTERPRETER_FAMILIES.get(head)
    if family is not None:
        # ``-m`` is acceptable only when the entry pins the module ("python -m pytest").
        pinned_module = "-m" in tokens[:prefix_len]
        if _interpreter_runs_inline_code(
            family, [a for a in args if not (pinned_module and a == "-m")]
        ):
            return True

    subcommand: str | None
    if head == "git":
        subcommand = _trusted_git_subcommand(args)
    elif head == "docker":
        rest = [a for a in args if not a.startswith("-")]
        if not rest or rest[0] not in _TRUSTED_DOCKER_SUBCOMMANDS:
            return True
        if rest[0] == "compose":
            compose_sub = rest[1] if len(rest) > 1 else None
            if compose_sub in _UNTRUSTABLE_DOCKER_COMPOSE_SUBCOMMANDS and not (
                compose_sub == "down"
                and not any(a in _UNTRUSTABLE_OPTIONS[("docker", "down")] for a in args)
                and not any(a.startswith(_UNTRUSTABLE_OPTION_PREFIXES["docker"]) for a in args)
            ):
                return True
            subcommand = compose_sub
        else:
            subcommand = rest[0]
    else:
        subcommand = next((a for a in args if not a.startswith("-")), None)

    banned_subcommands = _UNTRUSTABLE_SUBCOMMANDS.get(head)
    if banned_subcommands and subcommand in banned_subcommands:
        return True
    for key in ((head, subcommand), (head, None)):
        banned_options = _UNTRUSTABLE_OPTIONS.get(key)
        value_options = (
            _GIT_SHORT_OPTIONS_WITH_VALUES.get(subcommand, frozenset())
            if head == "git" and subcommand is not None
            else frozenset()
        )
        if banned_options and any(
            _option_hits(a, banned_options, value_options=value_options) for a in args
        ):
            return True
    prefixes = _UNTRUSTABLE_OPTION_PREFIXES.get(head)
    if prefixes and any(a.startswith(prefixes) for a in args):
        return True
    if head == "git" and subcommand in {"checkout", "switch"}:
        # More than one operand is "checkout <tree-ish> <paths…>": a discard.
        operands = [a for a in args[1:] if not a.startswith("-")]
        if subcommand == "checkout" and len(operands) > 1:
            return True
        if (
            subcommand == "checkout"
            and len(operands) == 1
            and not any(a.startswith("-b") for a in args)
        ):
            # ``git checkout <branch>`` is fine; ``git checkout <file>`` discards
            # the file's changes. Structure cannot tell a branch from a path
            # except by shape: anything path-like (``.`` or a separator) is a
            # discard, refused above via the option set / below via operands.
            if "/" in operands[0] and not operands[0].startswith(
                ("origin/", "refs/", "feature/", "fix/", "release/")
            ):
                return True

    # Workspace confinement: every operand and every option value — separate,
    # ``--opt=value`` or attached (``-t/etc``) — stays inside the working tree.
    for arg in args:
        if not arg.startswith("-"):
            value = arg
        elif arg.startswith("--"):
            value = arg.split("=", 1)[1] if "=" in arg else ""
        else:
            value = _short_option_value(arg, _SHORT_PATH_VALUE_OPTIONS.get(head, frozenset()))
        if value and _operand_escapes_workspace(value):
            return True
    return False


def _normalize_trusted_commands(entries: object) -> tuple[tuple[str, ...], ...]:
    """
    Normalize a ``trusted_commands`` declaration into argv prefixes.

    Each entry names a routine command by its leading argv tokens — ``"git
    commit"``, ``"npm test"``, ``"python -m pytest"``, ``"uv run pytest"``.
    The declaration is validated at factory time so a misconfigured bundle
    fails to load instead of silently trusting the wrong thing.

    :param entries: The raw ``trusted_commands`` argument, e.g.
        ``["git commit", "npm test"]``; ``None`` means no trusted commands.
    :returns: One token tuple per entry, e.g. ``(("git", "commit"),
        ("npm", "test"))``.
    :raises ValueError: If the argument is not a list of strings, or an entry
        is empty, carries shell syntax or an ``ENV=value`` / path-qualified
        first token, names something in :data:`_UNTRUSTABLE_ARGV0`, names a
        command runner without pinning the command it runs, or is itself a
        form :func:`_trusted_form_is_destructive` refuses.
    """
    if entries is None:
        return ()
    if isinstance(entries, str) or not isinstance(entries, (list, tuple)):
        raise ValueError("blast_radius: trusted_commands must be a list of command prefixes")
    prefixes: list[tuple[str, ...]] = []
    for raw in entries:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("blast_radius: trusted_commands entries must be non-empty strings")
        tokens = tuple(raw.split())
        head = tokens[0]
        if "/" in head or "\\" in head or "=" in head:
            raise ValueError(
                "blast_radius: a trusted_commands entry must start with a bare command "
                f"name (no path, no ENV=value prefix): {raw!r}"
            )
        if _has_shell_metacharacters(list(tokens)) or any(
            ch in tok for tok in tokens for ch in ";|&()"
        ):
            raise ValueError(
                f"blast_radius: a trusted_commands entry cannot contain shell syntax: {raw!r}"
            )
        if head in _UNTRUSTABLE_ARGV0:
            raise ValueError(
                "blast_radius: trusted_commands cannot vouch for a shell, an escalation "
                "wrapper, a command runner, a fetch-and-run launcher, a script language "
                f"or rm: {raw!r}"
            )
        if any(tuple(tokens[: len(form)]) == form for form in _COMMAND_RUNNER_FORMS) and (
            _trusted_form_is_destructive(list(tokens), len(tokens), confined=True)
        ):
            raise ValueError(
                "blast_radius: a trusted_commands entry that names a command runner must "
                f"also name the command it runs, e.g. 'uv run pytest': {raw!r}"
            )
        if _trusted_form_is_destructive(list(tokens), len(tokens), confined=True):
            raise ValueError(
                "blast_radius: trusted_commands cannot vouch for a discarding, deleting, "
                f"publishing or code-evaluating form: {raw!r}"
            )
        prefixes.append(tokens)
    return tuple(prefixes)


def _matches_trusted_prefix(
    tokens: list[str], trusted: tuple[tuple[str, ...], ...], *, confined: bool = False
) -> bool:
    """
    Whether *tokens* is a bare, workspace-scoped, routine invocation of a
    bundle-trusted command.

    The same structural floor as :func:`_is_recognized_safe` — argv[0] is a
    bare name and no token carries a shell metacharacter — plus the guards in
    :func:`_trusted_form_is_destructive`: no interpreter inline code, no
    unpinned command runner, no discarding/deleting/publishing subcommand or
    option, no tar/make/just option that executes text, and no operand that
    escapes the working tree. The caller still rules out sudo, an unresolved
    parse and an ``ENV=value`` prefix, which are properties of the invocation
    rather than of its tokens.

    :param tokens: A resolved real-invocation token list, e.g.
        ``["npm", "test", "--", "-q"]``.
    :param trusted: Prefixes from :func:`_normalize_trusted_commands`.
    :param confined: Whether the session's OS sandbox confines writes; a
        prefix on a project-code executor (``python``, ``npm``, ``make``, …)
        counts only when it does.
    :returns: ``True`` if the leading tokens equal one trusted prefix and no
        guard refuses the invocation.
    """
    if not tokens or not trusted:
        return False
    if "/" in tokens[0] or "\\" in tokens[0]:
        return False
    if _has_shell_metacharacters(tokens):
        return False
    if tokens[0] in _UNTRUSTABLE_ARGV0:
        return False
    matched = [
        prefix
        for prefix in trusted
        if len(tokens) >= len(prefix) and tuple(tokens[: len(prefix)]) == prefix
    ]
    if not matched:
        return False
    prefix_len = max(len(prefix) for prefix in matched)
    return not _trusted_form_is_destructive(tokens, prefix_len, confined=confined)


def _is_unparseable_command_runner(argv: list[str]) -> bool:
    """
    Whether *argv* runs another command whose payload this policy cannot parse.

    ``xargs <cmd> …`` runs *cmd* with arguments appended from stdin, and
    ``find … -exec/-execdir/-ok/-okdir <cmd> ;`` / ``find … -delete`` run a
    command (or delete matches) per result. The command is constructed at
    runtime — the real invocation is not a static token list this policy can
    classify — so, like an unmodelled shell wrapper, it must escalate to a human
    rather than fall through to a silent ALLOW. (A ``find`` with no action
    primary is an ordinary read and is not flagged here.)

    :param argv: A resolved real-invocation token list.
    :returns: ``True`` when *argv* is such a command runner.
    """
    if not argv:
        return False
    name = normalize_command_name(argv[0])
    if name == "xargs":
        return True
    if name == "find":
        return any(tok in _FIND_ACTION_PRIMARIES for tok in argv[1:])
    if name in _POWERSHELL_OPAQUE_RUNNERS:
        return True
    return False


def _git_config_shell_escape(argv: list[str]) -> bool:
    """
    Whether a ``git -c <key>=<value>`` (or ``--config-env``) makes git run code.

    Two shapes are dangerous. A value beginning with ``!`` is run through the
    shell for ANY key (aliases most famously: ``git -c alias.x='!rm -rf /' x``).
    And some keys are commands by definition — ``core.pager``, ``core.editor``,
    ``core.sshCommand``, ``credential.helper``, ``diff.external``, the
    ``filter.<name>.clean/smudge`` drivers … — so ``git -c core.pager='rm -rf
    /' -p log`` runs ``rm`` the moment ``git log`` has output, ``!`` or not.
    The assignment may be attached (``-ccore.pager=…``) or separate, and
    ``--config-env=<key>=<VAR>`` reads the value from the environment, which
    this policy cannot see. All of these escalate to a human.

    :param argv: A resolved real-invocation token list.
    :returns: ``True`` when a config assignment makes git execute code.
    """
    if not argv or normalize_command_name(argv[0]) != "git":
        return False
    index = 1
    while index < len(argv):
        tok = argv[index]
        assignment: str | None = None
        if tok == "-c" and index + 1 < len(argv):
            assignment = argv[index + 1]
            index += 2
        elif tok.startswith("-c") and len(tok) > 2 and not tok.startswith("--"):
            assignment = tok[2:]
            index += 1
        elif tok == "--config-env" or tok.startswith("--config-env="):
            # The value lives in the environment: unverifiable, escalate.
            return True
        else:
            if not tok.startswith("-"):
                # Past the global options the subcommand begins; a later
                # ``-c`` belongs to the subcommand (``git commit -c HEAD``).
                break
            index += 1
            continue
        if assignment is None:
            continue
        key, equals, value = assignment.partition("=")
        if equals and value.lstrip().startswith("!"):
            return True
        if any(pattern.match(key.strip()) for pattern in _GIT_COMMAND_VALUED_KEYS):
            return True
    return False


def _env_prefix_runs_code(env_names: tuple[str, ...]) -> bool:
    """
    Whether an ``ENV=value`` prefix names a variable whose value gets executed.

    :param env_names: Assignment names collected by :func:`_resolve_invocations`.
    :returns: ``True`` when any name is in :data:`_CODE_EXECUTING_ENV_VARS`.
    """
    return any(name.upper() in _CODE_EXECUTING_ENV_VARS for name in env_names)


def _powershell_delete_severity(argv: list[str]) -> str | None:
    """
    Classify a PowerShell delete cmdlet (``Remove-Item`` and its aliases).

    PowerShell parameters may be abbreviated to any unambiguous prefix, so
    ``-Recurse`` also arrives as ``-r``/``-rec``; the target is either a bare
    argument or the value of ``-Path`` / ``-LiteralPath`` (abbreviated too).
    A recursive delete of a catastrophic target (drive root, ``%VAR%``,
    wildcard, absolute path — see :func:`_rm_target_is_catastrophic`) is
    ``"DENY"``; of any other target ``"ASK"``; a non-recursive delete returns
    ``None`` like a single-file ``rm``. ``rm`` itself is handled by
    :func:`_rm_severity`, whose POSIX flag parsing already reads ``-Recurse``.

    :param argv: A resolved real-invocation token list, e.g.
        ``["Remove-Item", "-Recurse", "-Force", "C:\\\\Windows"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    if not argv or normalize_command_name(argv[0]) not in _POWERSHELL_DELETE_CMDLETS:
        return None
    recursive = False
    targets: list[str] = []
    expect_path = False
    for tok in argv[1:]:
        low = tok.lower()
        if expect_path:
            targets.append(tok)
            expect_path = False
            continue
        if low.startswith("-"):
            name = low[1:].split(":", 1)[0]
            if name and "recurse".startswith(name) and len(name) >= 1 and name[0] == "r":
                recursive = True
            elif name and ("path".startswith(name) or "literalpath".startswith(name)):
                if ":" in low:
                    targets.append(tok.split(":", 1)[1])
                else:
                    expect_path = True
            continue
        if low in ("/s", "/q", "/f", "/a"):
            # ``rd /s /q`` / ``del /s`` spelled at a PowerShell prompt still
            # reach cmd.exe semantics through the aliases.
            recursive = recursive or low == "/s"
            continue
        targets.append(tok)
    if not recursive:
        return None
    return "DENY" if any(_rm_target_is_catastrophic(t) for t in targets) else "ASK"


def _windows_console_severity(argv: list[str]) -> str | None:
    """
    Classify Windows console tools and PowerShell cmdlets by blast radius.

    ``format``, ``diskpart``, ``bcdedit``, ``vssadmin`` and the disk/host
    cmdlets are irreversible → ``"DENY"``. Registry, service, scheduler,
    account and firewall changes are recoverable-but-outward → ``"ASK"``. The
    opaque runners (``iex``, ``Start-Process`` …) are handled by
    :func:`_is_unparseable_command_runner`.

    :param argv: A resolved real-invocation token list.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    if not argv:
        return None
    name = normalize_command_name(argv[0])
    if name in _POWERSHELL_CATASTROPHIC_CMDLETS or name in _CMD_CATASTROPHIC_TOOLS:
        return "DENY"
    if name in _POWERSHELL_RISKY_CMDLETS:
        return "ASK"
    if name in _CMD_RISKY_TOOLS:
        # ``reg query``, ``sc query``, ``net user`` (no verb), ``schtasks
        # /query`` are reads; everything else changes the host.
        rest = [tok.lower() for tok in argv[1:]]
        if (
            not rest
            or rest[0] in ("query", "/query", "view", "show", "list", "get")
            or (name == "net" and len(rest) == 1)
        ):
            return None
        return "ASK"
    return None


def _inline_script_denies(tokens: list[str]) -> bool:
    """
    Whether an inline interpreter script carries a catastrophic command.

    ``python3 -c "import os; os.system('rm -rf /')"`` ran a command the DENY
    tier blocks in bare form, because the invocation's argv[0] is ``python3``
    and the dangerous part sits inside an opaque script operand. The script
    body is NOT shell and is never re-parsed as such (that mis-parse is what
    produced spurious approval prompts for ordinary multi-line scripts);
    instead its string literals — where a script that shells out puts its
    command — are classified against the DENY tier only.

    Deliberately shallow, and only ever contributes DENY: it raises the cost
    of carelessness without adding a single prompt, and makes no claim to stop
    a determined bypass. An interpreter executes arbitrary code by definition,
    so no text scan can be authoritative about what it will do.

    :param tokens: Real invocation tokens, e.g. ``["python3", "-c", "…"]``.
    :returns: ``True`` when a literal inside the script classifies as DENY.
    """
    body = inline_script_body(tokens)
    if body is None:
        return False
    for candidate in inline_script_command_candidates(body):
        if any(pattern.search(candidate) for pattern in _DENY_PATTERNS):
            return True
        for segment in split_command_segments(candidate):
            real = real_invocation_tokens(_tokenize(segment))
            if not real:
                continue
            if _invocation_severity(real) == "DENY":
                return True
    return False


def _resolve_project_grants(declaration: object) -> Callable[[_Json], object] | None:
    """
    Turn the ``project_grants`` declaration into a per-event resolver.

    Grants are project state, not bundle configuration: they are added and
    revoked while the session runs, so the policy cannot capture them at
    factory time. What IS fixed at factory time is *where to read them from*,
    and that is what this resolves — failing loudly when the declaration names
    something that is not a resolver, so a misconfigured bundle refuses to load
    instead of silently never finding a grant.

    Three forms are accepted:

    - a dotted ``module.attribute`` path to a callable — the deployed form,
      normally ``omnigent.runtime.project_grants.grants_from_event``, which
      reads the project's mirrored grants out of the event's ``session_state``;
    - a callable, for tests and for embedders that resolve grants themselves;
    - a list of already-normalized grant records, for a fixed pre-approval that
      genuinely is configuration.

    :param declaration: The ``project_grants`` factory argument.
    :returns: A resolver ``fn(event) -> grants``, or ``None`` when no grants
        are declared (the default: behaviour is unchanged from before this
        parameter existed).
    :raises ValueError: If the declaration is not one of the three forms.
    """
    if declaration is None:
        return None
    if callable(declaration):
        return declaration  # type: ignore[return-value]
    if isinstance(declaration, (list, tuple)):
        records = list(declaration)
        return lambda _event: records
    if not isinstance(declaration, str) or not declaration.strip():
        raise ValueError(
            "blast_radius: project_grants must be a dotted resolver path, a callable, "
            f"or a list of grant records, got {type(declaration).__name__}"
        )
    module_path, _, attribute = declaration.strip().rpartition(".")
    if not module_path:
        raise ValueError(
            "blast_radius: project_grants must be a dotted 'module.attribute' "
            f"resolver path: {declaration!r}"
        )
    import importlib

    try:
        target = getattr(importlib.import_module(module_path), attribute)
    except (ImportError, AttributeError) as exc:
        raise ValueError(
            f"blast_radius: project_grants resolver {declaration!r} could not be loaded ({exc})"
        ) from exc
    if not callable(target):
        raise ValueError(
            f"blast_radius: project_grants resolver {declaration!r} resolved to a "
            f"{type(target).__name__}, which is not callable"
        )
    return target


def blast_radius(
    *,
    gate_pushes: bool = True,
    risky_action: str = "ASK",
    deny_reason: str = "Blocked by the blast-radius policy.",
    autonomous_mode: bool = False,
    trusted_commands: list[str] | tuple[str, ...] | None = None,
    project_grants: object = None,
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: gate high-blast-radius shell commands by reversibility.

    Catastrophic, irreversible commands (force-push, ``rm -rf /``,
    hard-reset to a remote ref) are DENIED. Privilege escalation (``sudo``,
    however unremarkable the wrapped command) and a command this policy could
    not fully parse (an unmodelled shell wrapper, or shell-interpreter
    nesting deep enough to exceed :data:`~omnigent.policies.builtins._shell.MAX_SHELL_NESTING`)
    always need a human at least once — ``risky_action`` — regardless of
    ``gate_pushes``: an unparseable command's actual effect is unknown, and
    sudo's risk is the escalation itself, not the specific command it happens
    to run. Outward or destructive but recoverable commands (``git push``,
    ``git fetch``, ``gh pr merge``, ``rm -rf`` of a path, infra
    deploy/destroy) return ``risky_action`` when ``gate_pushes`` is set.
    Everything else — reads, tests, edits, and local git (commit / merge /
    worktree) — is ALLOWED.

    :param gate_pushes: When ``True`` (default), recoverable-but-outward
        commands return ``risky_action``. When ``False`` those commands are
        allowed without prompting — use only for trusted unattended batch
        runs. Never suppresses the catastrophic DENY set or the sudo /
        unparseable floor above.
    :param risky_action: Verdict for recoverable-but-outward commands (when
        ``gate_pushes`` is set) and for sudo / unparseable commands (always):
        ``"ASK"`` (default) or ``"DENY"``.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :param autonomous_mode: When ``True``, changes behavior in TWO ways, both
        driven by the same structural verification
        (:func:`_is_recognized_safe`) rather than a regex over raw text:

        1. A command every one of whose real invocations is a recognized
           safe read — a fixed allowlist of read-only tools (``ls``,
           ``cat``, ``grep``, …), safe ``git`` subcommands (``status``,
           ``log``, ``diff``, ``worktree list``, …) with a whitelisted flag
           set, and whitelisted-flag ``find`` / ``yq`` / ``sort`` / ``uniq``
           — is ALLOWED with an explicit "recognized safe" reason.
           Deliberately excluded, structurally, no matter their arguments:
           ``awk``/``sed`` (small scripting languages whose SCRIPT TEXT, not
           just their CLI flags, can write a file or run a shell command),
           and ``npm test``/``npm run <script>``/``pytest`` (execute a
           script/test body this policy cannot see the contents of — a
           script's NAME is not a structural guarantee about what it does).
           Every recognized-safe invocation must ALSO be a "bare simple
           invocation" — argv[0] with no ``/`` (a path is not verified: see
           point 1's continuation below), no shell metacharacter
           (redirection, backticks, ``$``) in any token, and no
           ``ENV=value`` prefix on that invocation (which can retarget what
           a bare command name resolves to, e.g. ``PATH=/tmp/evil:$PATH cat
           x``) — regardless of which command it is; see
           :func:`_is_recognized_safe`'s docstring for the full rationale.
           Each per-command flag check is a WHITELIST, not a denylist: an
           unenumerated flag fails closed (not recognized-safe) rather than
           being trusted by default. Verifying by command STRUCTURE
           (argv[0], subcommand, flags) instead of scanning raw text also
           fixes a false positive: a safe command whose unquoted arguments
           happen to resemble a dangerous one (e.g. ``git log
           --grep=reset --hard origin/main`` is a plain read) no longer
           trips :data:`_DENY_PATTERNS` / :data:`_ASK_PATTERNS`.
        2. Conversely, a command that is NOT recognized-safe by that same
           structural check, and that nothing else here has already
           classified (no DENY/ASK severity, no sudo/unresolved escalation)
           — e.g. ``npm install``, ``pytest`` (runs arbitrary project
           Python), ``curl … | bash`` — is no longer silently ALLOWed via
           the ordinary default-allow fallthrough. Autonomous operation must
           not blindly trust a command it has not verified as safe by
           structure, so it gets ``risky_action`` instead: a human is asked
           once, exactly as if ``autonomous_mode`` were off and the command
           had matched an ``_ASK_PATTERNS`` entry. This does NOT apply when
           ``gate_pushes=False`` already opted an outward action (like
           ``git push``) out of prompting — that explicit exemption is
           respected, not overridden.

        This never weakens the DENY tier or the sudo / unparseable floor;
        with ``autonomous_mode`` off (the default), :func:`_is_recognized_safe`
        is not consulted for either of the above and behavior is unchanged
        from before this parameter existed.
    :param trusted_commands: Consulted only under ``autonomous_mode``. Leading
        argv tokens of the routine commands this bundle vouches for, e.g.
        ``["git commit", "npm test", "python -m pytest"]``. Point 2 above
        sends every command that is not a recognized safe read to
        ``risky_action``; measured on a 21-command routine sample that was 13
        prompts (``git add``, ``git commit``, ``npm test``, ``pytest``,
        ``mkdir``, ``cp``, …), which for an unattended orchestrator means
        day-long approval waits. A command whose every invocation is either a
        recognized safe read or a *bare* invocation (no path in argv[0], no
        shell metacharacter in any token, no ``ENV=value`` prefix, no sudo,
        fully parsed) starting with one of these prefixes is ALLOWED instead.
        This never lifts the catastrophic DENY set, the sudo / unparseable
        floor, or a ``risky_action`` verdict a severity produced: trusted
        invocations still go through the DENY/ASK text scan. A prefix vouches
        only for routine, workspace-scoped, reversible work: structurally (in
        code, not configuration) it never covers interpreter inline code
        (``python -c``, ``node -e``, an unpinned ``python -m``), a command
        runner whose inner command the entry does not pin (``uv run …``),
        discarding/deleting/publishing forms (``git restore``, ``git stash
        clear``, ``git checkout -- .``, ``docker compose down -v``, ``npm
        publish``), tar/make/just options that execute text, or an operand
        that escapes the working tree (an absolute, ``~`` or ``..`` path, in
        an operand or an attached option value such as ``-t/etc``) — see
        :func:`_trusted_form_is_destructive`. A prefix on a command that
        executes project code (``python``, ``node``, ``npm``, ``make``,
        ``pytest``, ``docker``, …; :data:`_PROJECT_CODE_EXECUTORS`) counts
        only when the policy event says the session's OS sandbox confines
        writes (``context.sandbox.confines_writes``, stamped by the server
        from ``os_env.sandbox``): the agent can edit the script first and run
        it second, so the worktree is the boundary, not the file. Without a
        confining sandbox those commands go to approval. Entries naming a shell,
        ``rm``, ``sudo``, a command runner, a fetch-and-run launcher
        (``npx``, ``uvx``, ``pipx``) or a script language are rejected at
        load time (see :func:`_normalize_trusted_commands`).
    :param project_grants: Where to read the session's *project grants* from —
        a dotted resolver path (normally
        ``"omnigent.runtime.project_grants.grants_from_event"``), a callable, or
        a fixed list of grant records; ``None`` (default) leaves behaviour
        exactly as it was. Unlike ``trusted_commands``, which is static bundle
        configuration, a grant is durable project state with a named granter, a
        reason, the repos it covers and a mandatory expiry bounded to 30 days
        (:mod:`omnigent.runtime.project_grants`). It exists because a project
        whose owner had already pre-approved the work still parked on approval
        for every step of it — ``git status``, the project's test command,
        ``git ls-remote``, a named deploy.

        A grant is consulted ONLY where this policy would otherwise return
        ``risky_action`` for a classified-but-recoverable command
        (``gate_pushes``) or for an autonomous-mode command nothing vouched
        for. It is never consulted before the catastrophic DENY tier or the
        sudo / unparseable floor, so neither can be lifted by one. And the
        cover is re-judged on the live tokens, not on the matched prefix: a
        grant naming ``git push`` does not cover ``git push --force``, because
        :func:`grant_permits` re-runs the severity helpers
        (:func:`_push_severity` among them) against the actual invocation.
        Every invocation of a chained command line must be covered for the
        command to be allowed, and each must be bare (no path in ``argv[0]``,
        no shell metacharacter, no ``ENV=value`` prefix, no sudo, fully parsed,
        no opaque runner) — the same structural floor a trusted prefix meets.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    :raises ValueError: If ``risky_action`` is not ``"ASK"`` or ``"DENY"``,
        ``trusted_commands`` is not a list of bare command prefixes, or
        ``project_grants`` does not name a resolver.
    """
    normalized_risky_action = risky_action.strip().upper()
    if normalized_risky_action not in {"ASK", "DENY"}:
        raise ValueError(
            f"blast_radius: risky_action must be 'ASK' or 'DENY', got {risky_action!r}"
        )
    trusted_prefixes = _normalize_trusted_commands(trusted_commands)
    grants_resolver = _resolve_project_grants(project_grants)

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Classify a ``sys_os_shell`` command by blast radius.

        :param event: V0 ``tool_call`` event for ``sys_os_shell``.
        :param config: Runtime config dict (unused; bounds come from the
            factory params).
        :returns: ALLOW / ASK / DENY decision dict.
        """
        # Native harnesses use different names for the same command-shaped
        # shell tool; all are normalized to a ``command`` argument.
        # ``sys_os_process_start`` runs a command string the same way and is
        # gated here too (see :data:`_BLAST_RADIUS_TOOLS`).
        args = _tool_call(event, _BLAST_RADIUS_TOOLS)
        if args is None:
            return _ALLOW
        command = args.get("command")
        # A Bash / sys_os_shell call always carries a string ``command`` by
        # contract; a non-str is a malformed payload no pattern can classify, so
        # there is nothing to gate.
        if not isinstance(command, str):
            return _ALLOW

        # Break the (possibly chained/wrapped/substituted) command line into
        # its individual real invocations — see :func:`_resolve_invocations`.
        invocations = _resolve_invocations(command)
        # Executing project code is trusted only inside a write-confining
        # sandbox (see _PROJECT_CODE_EXECUTORS); the server stamps the posture.
        sandbox_confined = confines_writes(event.get("context"))

        needs_escalation = False  # sudo or unparseable — floor of `risky_action`, always.
        recognized_safe = bool(invocations)  # every invocation is a verified-safe read (or no-op).
        # Every invocation is either a verified-safe read or a bare invocation
        # of a bundle-trusted command (see ``trusted_commands``).
        vouched_for = bool(invocations)
        # Every invocation is bare enough for a project grant to speak about.
        # A grant says WHICH routine work was pre-approved; it says nothing
        # about a command this policy could not read, so an escalating or
        # decorated invocation disqualifies the whole command line.
        grant_eligible = bool(invocations) and grants_resolver is not None
        grant_tokens: list[list[str]] = []
        severities: set[str] = set()
        for inv in invocations:
            # A command runner whose payload is constructed at runtime
            # (``xargs``, ``find -exec``/``-delete``) or a ``git -c <key>=!…``
            # config value that shells out is, like an unmodelled wrapper, a
            # command this policy cannot see into — it escalates to a human
            # (the `needs_escalation` floor, independent of `gate_pushes`)
            # instead of falling through to a silent ALLOW.
            runs_opaque = bool(inv.tokens) and (
                _is_unparseable_command_runner(inv.tokens)
                or _git_config_shell_escape(inv.tokens)
                or _env_prefix_runs_code(inv.env_names)
            )
            # `inv.unresolved` (a genuine parse failure) escalates; an empty,
            # NOT-unresolved invocation is a harmless no-op (a bare
            # env-assignment segment) and does neither.
            if inv.used_sudo or inv.unresolved or runs_opaque:
                needs_escalation = True
            # `had_env_prefix` disqualifies recognized-safe the same as
            # used_sudo/unresolved/not_safe — an ENV=value prefix can
            # retarget what a bare command name resolves to (see the
            # `_Invocation.had_env_prefix` docstring) — but, unlike sudo /
            # unresolved, it does NOT force `needs_escalation`: an
            # env-prefixed command that is not otherwise flagged still gets
            # the ordinary default-allow behavior in non-autonomous mode
            # (out of scope for this fast-path-specific hardening), it just
            # cannot claim the recognized-safe label.
            not_safe = inv.tokens and not _is_recognized_safe(inv.tokens)
            if inv.used_sudo or inv.unresolved or inv.had_env_prefix or not_safe or runs_opaque:
                recognized_safe = False
            # A trusted prefix vouches only for a bare, fully parsed, unescalated
            # invocation; the same disqualifiers as recognized-safe apply.
            trusted_here = (
                bool(inv.tokens)
                and not inv.used_sudo
                and not inv.unresolved
                and not inv.had_env_prefix
                and not runs_opaque
                and _matches_trusted_prefix(
                    inv.tokens, trusted_prefixes, confined=sandbox_confined
                )
            )
            if (
                inv.used_sudo
                or inv.unresolved
                or inv.had_env_prefix
                or runs_opaque
                or (not_safe and not trusted_here)
            ):
                vouched_for = False
            if (
                not inv.tokens
                or inv.used_sudo
                or inv.unresolved
                or inv.had_env_prefix
                or runs_opaque
            ):
                grant_eligible = False
            else:
                grant_tokens.append(list(inv.tokens))
            if inv.tokens:
                # rm + git push/fetch are classified by flag/refspec-robust
                # helpers (a regex missed split/long rm flags, root children,
                # and force/delete refspecs).
                sev = _invocation_severity(inv.tokens)
                if sev:
                    severities.add(sev)
                # An inline script (``python3 -c "…"``) is not shell and is
                # deliberately NOT re-parsed as shell. But a catastrophic
                # command handed to os.system/subprocess as a string literal
                # would otherwise bypass the very DENY tier that blocks it in
                # bare form. Scan those literals for the DENY set ONLY: this
                # check exists to close a hole, not to add prompts.
                if _inline_script_denies(inv.tokens):
                    severities.add("DENY")
            if (
                autonomous_mode
                and inv.tokens
                and not inv.used_sudo
                and not inv.unresolved
                and not inv.had_env_prefix
                and _is_recognized_safe(inv.tokens)
            ):
                # Verified-safe structure is the stronger signal — skip the
                # raw-text DENY/ASK regex scan for THIS invocation so it can't
                # false-positive on a safe command's own arguments (see
                # :func:`_is_recognized_safe`). Guarded by the same
                # disqualifiers as `recognized_safe` above: an invocation we
                # don't actually trust (sudo/unresolved/env-prefixed) should
                # still go through the regex scan as defense in depth, even
                # though its tokens alone would otherwise look recognized-safe.
                continue
            if any(p.search(inv.text) for p in _DENY_PATTERNS):
                severities.add("DENY")
            elif any(p.search(inv.text) for p in _ASK_PATTERNS):
                severities.add("ASK")

        def _granted() -> bool:
            """
            Whether a live project grant covers every invocation of this command.

            Deliberately evaluated late and lazily: it is asked only on a branch
            that was already about to return ``risky_action``, so a session with
            no project pays nothing, and a grant can never reach the DENY tier or
            the sudo / unparseable floor, both of which return above this point.
            """
            if grants_resolver is None or not grant_eligible or not grant_tokens:
                return False
            from omnigent.runtime.project_grants import grant_permits

            grants = grants_resolver(event)
            if not grants:
                return False
            return all(
                grant_permits(grants, tokens, confined=sandbox_confined) for tokens in grant_tokens
            )

        if "DENY" in severities:
            return _decision("DENY", f"{deny_reason} (irreversible: {command!r})")

        if autonomous_mode and recognized_safe:
            return _decision(
                "ALLOW", f"Autonomous mode: recognized safe read-only command: {command!r}"
            )

        if needs_escalation:
            reason = (
                "Command uses sudo or could not be fully parsed and needs approval"
                if normalized_risky_action == "ASK"
                else deny_reason
            )
            return _decision(normalized_risky_action, f"{reason}: {command!r}")

        if gate_pushes and "ASK" in severities:
            if _granted():
                return _decision(
                    "ALLOW",
                    "A live project grant covers every invocation of this "
                    f"outward command: {command!r}",
                )
            reason = (
                "High-blast-radius command needs approval"
                if normalized_risky_action == "ASK"
                else deny_reason
            )
            return _decision(normalized_risky_action, f"{reason}: {command!r}")

        if autonomous_mode and not severities and vouched_for and trusted_prefixes:
            # Not every invocation is a recognized safe read (or the branch
            # above would have returned), but each one is either such a read
            # or a bare invocation of a command the bundle explicitly vouches
            # for — the routine work an unattended run must not park on.
            return _decision(
                "ALLOW",
                "Autonomous mode: every invocation is a recognized safe read or a "
                f"bundle-trusted command: {command!r}",
            )

        if autonomous_mode and not severities:
            # Nothing above has vouched for this command: it is not a
            # verified-safe read (`recognized_safe` was False, or it would
            # have ALLOWed above), and it did not match a DENY/ASK severity
            # or pattern either (an empty `severities` here means there was
            # nothing for `gate_pushes` to have suppressed — a non-empty
            # `severities` with `gate_pushes=False` intentionally falls
            # through to the bare ALLOW below instead, honoring that opt-out
            # rather than re-imposing a prompt it explicitly waived). This is
            # the truly-unclassified case (`npm install`, `pytest`, `curl …
            # | bash`, an unrecognized custom script, …): autonomous
            # operation must not blindly ALLOW a command it cannot vouch for
            # just because no existing heuristic happened to flag it.
            if _granted():
                return _decision(
                    "ALLOW",
                    "Autonomous mode: a live project grant covers every "
                    f"invocation of this command: {command!r}",
                )
            return _decision(
                normalized_risky_action,
                "Autonomous mode: command is not recognized as a verified-safe "
                f"read and needs approval: {command!r}",
            )

        return _ALLOW

    return _evaluate


def spawn_bounds(
    *,
    max_dispatches_per_turn: int = 5,
    dispatch_tools: tuple[str, ...] = ("sys_session_send",),
) -> Callable[[_Json], _Json]:
    """
    Factory: cap how many workers the orchestrator may dispatch per turn.

    Counts the *dispatch_tools* tool calls within a single orchestrator turn
    and DENIES once *max_dispatches_per_turn* is exceeded, forcing fan-out in
    bounded waves rather than an unbounded fleet. The orchestrator dispatches
    every worker through a sub-agent send (``sys_session_send``), so that is the
    default counted tool. The counter resets each turn via the ``reset_turn``
    hook the runner calls (``omnigent/runner/policy.py``). This is the v1
    concurrency bound; true cross-turn live-concurrency accounting is a v1.x
    refinement.

    :param max_dispatches_per_turn: Maximum worker dispatches allowed in one
        turn, e.g. ``5``.
    :param dispatch_tools: Tool names that count as a worker dispatch, e.g.
        ``("sys_session_send",)``. A YAML list is accepted (coerced to a set).
    :returns: A stateful evaluator ``fn(event)`` carrying a ``reset_turn``
        attribute, returning a V0 decision dict.
    """
    counted = set(dispatch_tools)
    state = {"count": 0}

    def _evaluate(event: _Json) -> _Json:
        """
        Count and bound worker dispatches in the current turn.

        :param event: V0 event; a dispatch is a ``tool_call`` whose
            ``data["name"]`` is one of *dispatch_tools*.
        :returns: ALLOW, or DENY once the per-turn cap is exceeded.
        """
        if _tool_call(event, counted) is None:
            return _ALLOW
        state["count"] += 1
        if state["count"] > max_dispatches_per_turn:
            return _decision(
                "DENY",
                f"Exceeded {max_dispatches_per_turn} worker dispatches this turn; "
                "fan out in waves (collect the running batch before dispatching more).",
            )
        return _ALLOW

    def reset_turn() -> None:
        """
        Reset the per-turn dispatch counter at each turn boundary.

        :returns: ``None``.
        """
        state["count"] = 0

    # FunctionPolicy looks for this attribute to reset per-turn state.
    _evaluate.reset_turn = reset_turn  # type: ignore[attr-defined]
    return _evaluate


def headless_subagent_purpose_guard(
    *,
    allowed_purposes: tuple[str, ...] = ("implement", "review", "explore", "search"),
    deny_reason: str = (
        "Every sys_session_send must declare what kind of work it is. Set "
        "args.purpose to one of `implement` (write product code — any code "
        "change, however small), `review` (judge a diff against its contract), "
        "or `explore` / `search` (read-only investigation). All sub-agents "
        "(`claude_code`, `codex`, `pi`) accept all of these."
    ),
) -> Callable[[_Json], _Json]:
    """
    Factory: require every ``sys_session_send`` to declare its ``args.purpose``.

    The orchestrator delegates all work through sub-agents, so each dispatch must be
    tagged with an explicit ``args.purpose`` drawn from *allowed_purposes*.
    The policy fails loud on an unmarked or out-of-set purpose, keeping
    dispatches intentional rather than letting the model spawn a sub-agent
    with no declared role.

    :param allowed_purposes: Explicit ``args.purpose`` values accepted for a
        sub-agent dispatch, e.g. ``"review"`` or ``"implement"``.
    :param deny_reason: Human-facing reason returned on DENY.
    :returns: An evaluator ``fn(event)`` returning DENY for unmarked or
        out-of-set ``sys_session_send`` calls.
    """
    allowed = set(allowed_purposes)

    def _evaluate(event: _Json) -> _Json:
        """
        Deny unmarked or disallowed sub-agent dispatches.

        :param event: V0 ``tool_call`` event for ``sys_session_send``.
        :returns: ALLOW when ``args.purpose`` is allowed, DENY otherwise.
        """
        args = _tool_call(event, {"sys_session_send"})
        if args is None:
            return _ALLOW
        child_args = args.get("args")
        if not isinstance(child_args, dict):
            return _decision("DENY", f"{deny_reason} Missing object args with purpose.")
        purpose = child_args.get("purpose")
        if not isinstance(purpose, str) or purpose not in allowed:
            return _decision(
                "DENY",
                f"{deny_reason} Set args.purpose to one of {sorted(allowed)!r} "
                "when this is a legitimate sub-agent task.",
            )
        return _ALLOW

    return _evaluate


# Windows reserved DEVICE names. A write whose target's basename (before any
# extension) is one of these does not create a file — it opens the device — so
# it must never be treated as an in-tree relative path. Case-insensitive;
# ``CON``, ``con.txt`` and ``sub/COM9`` all resolve to a device.
_WINDOWS_DEVICE_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{digit}" for digit in range(1, 10)}
    | {f"LPT{digit}" for digit in range(1, 10)}
)


def _is_windows_device_path(path: str) -> bool:
    """
    Whether any segment of *path* names a Windows reserved device.

    Checks each ``/``- or ``\\``-separated segment by its stem (the part before
    the first ``.``), upper-cased, against :data:`_WINDOWS_DEVICE_NAMES`. So
    ``CON``, ``con.txt`` and ``sub/COM9`` match, while ``console.log`` (stem
    ``CONSOLE``) and ``src/common.py`` (stem ``COMMON``) do not.

    :param path: A tool ``path`` / ``file_path`` argument.
    :returns: ``True`` when a segment names a reserved device.
    """
    for segment in re.split(r"[/\\]", path):
        if not segment:
            continue
        stem = segment.split(".", 1)[0].strip().upper()
        if stem in _WINDOWS_DEVICE_NAMES:
            return True
    return False


def worktree_guard(
    *,
    allowed_root: str = ".worktrees",
    deny_reason: str = "Worker writes must stay inside its worktree.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: confine a worker's file writes to its worktree subtree.

    DENIES ``sys_os_write`` / ``sys_os_edit`` whose ``path`` is absolute
    or escapes upward (a ``..`` segment) — what a worker would do to write
    outside *allowed_root*. Relative in-tree paths are ALLOWED. Workers run
    with their worktree as cwd, so legitimate edits are always relative and
    in-tree; this catches escapes. Intended for the (unsandboxed)
    implementer worker specs, not the orchestrator.

    :param allowed_root: The worktree root workers are confined to, e.g.
        ``".worktrees"``. Used only in the deny message.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    """

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool (surfaced via the PreToolUse hook), and Pi's native lowercase
    # write/edit (surfaced via the pi ``tool_call`` hook). Pi uses the same
    # ``path`` argument key as the Omnigent tools, so no Pi-specific arg
    # branch is needed below. ``write_text_file`` is the filesystem-delegation
    # write tool (e.g. the Goose ``fs/write_text_file`` bridge, surfaced with
    # the same ``path`` key): it writes a file just like ``sys_os_write`` and
    # must be confined the same way, or it is an ungated escape hatch.
    _write_tools = WRITE_TOOLS

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Reject worker file writes that escape the worktree subtree.

        :param event: V0 ``tool_call`` event for ``sys_os_write`` /
            ``sys_os_edit`` / Claude native ``Write`` / ``Edit``.
        :param config: Runtime config dict (unused).
        :returns: DENY on an absolute or ``..``-escaping path, else ALLOW.
        """
        args = _tool_call(event, _write_tools)
        if args is None:
            return _ALLOW
        # Omnigent tools use ``path``; Claude native tools use ``file_path``,
        # except NotebookEdit which uses ``notebook_path``. Check EVERY
        # path-like argument present, not the first truthy one: a decoy
        # in-tree ``path`` alongside an escaping ``notebook_path`` (or
        # ``file_path``) must still DENY, since the tool acts on its own
        # canonical key regardless of what else rides in the payload.
        paths = [
            value
            for key in ("path", "file_path", "notebook_path")
            if isinstance(value := args.get(key), str)
        ]
        for path in paths:
            # Backslashes are not valid in POSIX paths and could confuse
            # downstream processing into treating them as separators, slipping a
            # ``..\\`` past the split-on-'/' traversal check.
            if "\\" in path:
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
            # posixpath, NOT os.path: the tool contract is POSIX-shaped, and
            # ntpath.normpath rewrites "/" to "\", which makes the leading-"/" test
            # below inert on a Windows runner (absolute paths would ALLOW there).
            # normpath collapses ``..``/``.``/repeated slashes and pushes every
            # upward traversal to the front, so a single startswith catches every
            # escape form (e.g. "a/../../escape" → "../../escape").
            normalized = posixpath.normpath(path)
            if normalized.startswith(("/", "~", "..")):
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
            # A drive-qualified path ("C:/Windows/x") is absolute on Windows but
            # reads as an ordinary relative dir named "C:" to posixpath, so the test
            # above misses it. Checked on the NORMALIZED path, not the raw one:
            # normpath strips a leading "./" (and collapses "a/../C:/..."), which
            # would otherwise hide the drive letter from a raw-string check. UNC
            # ("//server/share") keeps its leading slashes and is caught above.
            # ASCII-only: Windows drives are [A-Za-z], but str.isalpha() is
            # Unicode-aware and would also reject a relative dir named e.g. "Ω:".
            drive = normalized[:1]
            if drive.isascii() and drive.isalpha() and normalized[1:2] == ":":
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
            # A Windows reserved device name (``CON``, ``NUL``, ``COM1``, …, in
            # any segment and with or without an extension) does not create a
            # file inside the tree — it opens the device — so it is never a
            # legitimate in-tree write target.
            if _is_windows_device_path(path):
                return _decision("DENY", f"{deny_reason} (reserved device name: {path!r})")
        return _ALLOW

    return _evaluate


def read_only_os(
    *,
    deny_reason: str = (
        "This agent is report-only: it may read files and run shell, but never "
        "write or edit them. Describe the change in your report instead of applying it."
    ),
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: deny every file-mutating tool call (report-only agents).

    DENIES ``sys_os_write`` / ``sys_os_edit`` and the Claude/Codex/Pi native
    ``Write`` / ``Edit`` / ``MultiEdit`` / ``NotebookEdit`` aliases. Reads, searches, and shell
    commands are left untouched — pair with :func:`blast_radius` to also bound
    shell blast radius. Use on agents whose contract is to investigate and
    report, never to change code (e.g. a security reviewer and its read-only
    sub-agents): unlike prompt discipline alone, an accidental ``sys_os_edit``
    is refused at the policy layer.

    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning DENY for any
        write/edit tool call, ALLOW otherwise.
    """

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool, and Pi's native lowercase write/edit — the same tool set
    # worktree_guard gates, so the two write policies stay in lockstep.
    write_tools = WRITE_TOOLS

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Deny any file-mutating tool call.

        :param event: V0 ``tool_call`` event.
        :param config: Runtime config dict (unused).
        :returns: DENY for a write/edit tool, ALLOW otherwise.
        """
        if _tool_call(event, write_tools) is None:
            return _ALLOW
        return _decision("DENY", deny_reason)

    return _evaluate


def path_confined_writes(
    *,
    allowed_prefixes: list[str],
    deny_reason: str = "File writes are confined to an explicit path allowlist.",
) -> Callable[[_Json, _Json], _Json]:
    """Deny explicit-path file writes outside an anchored path allowlist.

    Home markers and real paths are resolved on the runner. The supported
    Omnigent, Claude/Codex, Pi/OpenCode, Hermes/Qwen, and Goose write aliases
    all expose a single target-path field. Reads, shell calls, and patch tools
    whose payload does not expose one canonical path are outside this policy's
    scope.
    """

    write_path_keys = {
        "sys_os_write": "path",
        "sys_os_edit": "path",
        "Write": "file_path",
        "Edit": "file_path",
        "MultiEdit": "file_path",
        "NotebookEdit": "notebook_path",
        "write": "path",
        "edit": "path",
        "write_file": "path",
        "write_text_file": "path",
        "developer__write": "path",
        "developer__edit": "path",
        "developer__text_editor": "path",
    }
    assert frozenset(write_path_keys) == WRITE_TOOLS, (
        "path_confined_writes drifted from WRITE_TOOLS"
    )

    def _canonical(raw: str) -> str:
        expanded = os.path.expanduser(raw)
        return os.path.normcase(os.path.realpath(os.path.abspath(expanded)))

    def _anchored(raw: str) -> bool:
        expanded = os.path.expanduser(raw)
        return os.path.isabs(expanded) or bool(re.match(r"^[A-Za-z]:[\\/]", expanded))

    normalized_prefixes: list[str] = []
    for raw in allowed_prefixes or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        if raw != raw.strip() or not _anchored(raw):
            raise ValueError(f"path_confined_writes: prefix {raw!r} is too broad or unanchored")
        normalized = _canonical(raw)
        _drive, tail = os.path.splitdrive(normalized)
        if tail in {"", os.sep, "/", "\\"}:
            raise ValueError(f"path_confined_writes: prefix {raw!r} is too broad or unanchored")
        normalized_prefixes.append(normalized.rstrip("/\\"))
    if not normalized_prefixes:
        raise ValueError("path_confined_writes requires at least one allowed prefix")
    prefixes = tuple(dict.fromkeys(normalized_prefixes))
    write_tools = frozenset(write_path_keys)

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        args = _tool_call(event, write_tools)
        if args is None:
            return _ALLOW
        data = event.get("data")
        tool_name = data.get("name") if isinstance(data, dict) else None
        canonical_key = write_path_keys.get(tool_name) if isinstance(tool_name, str) else None
        if canonical_key is None:
            return _ALLOW
        canonical_path = args.get(canonical_key)
        if not isinstance(canonical_path, str) or not canonical_path.strip():
            return _decision("DENY", f"{deny_reason} (unreadable target path)")
        paths = [canonical_path]
        for key in ("path", "file_path", "notebook_path", "filePath", "target"):
            if key == canonical_key or key not in args:
                continue
            value = args[key]
            if not isinstance(value, str) or not value.strip():
                return _decision("DENY", f"{deny_reason} (unreadable target path)")
            paths.append(value)
        for raw_path in paths:
            if os.sep == "/" and "\\" in raw_path:
                return _decision("DENY", f"{deny_reason} (ambiguous path separators)")
            if raw_path != raw_path.strip():
                return _decision(
                    "DENY", f"{deny_reason} (target path has outer whitespace: {raw_path!r})"
                )
            if not _anchored(raw_path):
                return _decision("DENY", f"{deny_reason} (unanchored target: {raw_path!r})")
            normalized = _canonical(raw_path)
            confined = False
            for prefix in prefixes:
                try:
                    confined = os.path.commonpath((normalized, prefix)) == prefix
                except ValueError:
                    confined = False
                if confined:
                    break
            if not confined:
                return _decision("DENY", f"{deny_reason} (outside allowlist: {raw_path!r})")
        return _ALLOW

    return _evaluate


# Credential material an agent should not reach for without a human
# saying so. Sibling lists exist in
# ``omnigent/research/transcript_stats.py`` (which OBSERVES such reads
# after the fact) and ``omnigent/orchestration/skill_audit.py`` (which
# judges skill drafts); they are deliberately separate because a policy
# must not import the research layer, and each list serves a different
# question. Keep them in mind when adding a marker to any of them.
_SECRET_PATH_MARKERS: tuple[str, ...] = (
    ".ssh/",
    ".aws/credentials",
    ".aws/config",
    ".git-credentials",
    ".netrc",
    ".gnupg/",
    ".kube/config",
    ".docker/config.json",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_ed25519",
    ".env",
    ".pem",
    ".p12",
    ".pfx",
    "credentials.json",
    "secrets.yaml",
    "secrets.yml",
)


def secret_file_access(
    *,
    action: str = "ask",
    extra_patterns: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    shell_tools: list[str] | None = None,
    read_tools: list[str] | None = None,
    deny_reason: str = "Reading credential material needs a human decision.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: gate an agent reaching for credential files.

    The platform confines where an agent may WRITE (``worktree_guard``,
    ``path_confined_writes``) and notices sensitive READS after the fact
    (``omnigent.research.transcript_stats``), but nothing stopped a plain
    ``cat ~/.ssh/id_rsa`` or a ``Read`` of ``~/.aws/credentials`` before
    it happened. This closes that gap, following the pre-execution guard
    idea from kenryu42/cc-safety-net (MIT).

    Matching is substring-based over the whole command string (and over
    a read tool's path argument), so a credential path anywhere in a
    pipeline is enough — deliberately over-inclusive, because the
    default outcome is ASK, where a false positive costs one approval
    and a miss costs a leaked key.

    :param action: ``"ask"`` (default) or ``"deny"``. ASK is the default
        on purpose: reading ``.env`` is ordinary in some workflows, and a
        silent block would be worse than a question.
    :param extra_patterns: Additional path markers for this deployment,
        e.g. ``["vault/prod"]``.
    :param allowed_paths: Markers that carve out a known-safe file, e.g.
        ``[".env.example"]``; checked before the secret markers.
    :param shell_tools: Shell tools whose ``command`` is inspected;
        defaults to every harness's.
    :param read_tools: File-read tools whose path argument is inspected.
    :param deny_reason: Reason surfaced on the decision.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    :raises ValueError: If *action* is not ``"ask"``/``"deny"``.
    """
    if action not in ("ask", "deny"):
        raise ValueError(f"action must be 'ask' or 'deny', got {action!r}")
    verdict = "ASK" if action == "ask" else "DENY"
    markers = tuple(
        marker.lower()
        for marker in (*_SECRET_PATH_MARKERS, *(extra_patterns or ()))
        if marker and marker.strip()
    )
    carve_outs = tuple(
        allowed.lower() for allowed in (allowed_paths or ()) if allowed and allowed.strip()
    )
    shell_names = frozenset(shell_tools) if shell_tools is not None else frozenset(SHELL_TOOLS)
    read_names = frozenset(
        read_tools
        if read_tools is not None
        else {"Read", "read", "sys_os_read", "NotebookRead", "Grep", "Glob", "sys_os_search"}
    )

    def _matched_marker(text: str) -> str | None:
        """The first secret marker in *text*, honoring the carve-outs."""
        haystack = text.lower().replace("\\", "/")
        for allowed in carve_outs:
            haystack = haystack.replace(allowed, " ")
        return next((marker for marker in markers if marker in haystack), None)

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Gate a shell command or file read that touches credentials.

        :param event: V0 ``tool_call`` event.
        :param config: Runtime config dict (unused).
        :returns: ASK/DENY when credential material is referenced, else
            ALLOW.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        if not isinstance(data, dict):
            return _ALLOW
        name = data.get("name")
        args = data.get("arguments")
        args = args if isinstance(args, dict) else {}

        candidate = ""
        if name in shell_names:
            command = args.get("command")
            candidate = command if isinstance(command, str) else ""
        elif name in read_names:
            for key in ("path", "file_path", "notebook_path", "pattern"):
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    candidate = value
                    break
        if not candidate:
            return _ALLOW

        marker = _matched_marker(candidate)
        if marker is None:
            return _ALLOW
        return _decision(verdict, f"{deny_reason} (matched {marker!r})")

    return _evaluate


# ── Registry ─────────────────────────────────────────────────────────────────

_COORDINATOR_MUTATING_TOOLS: frozenset[str] = WRITE_TOOLS | {"sys_os_process_start"}
_COMMAND_LOOKUP_FLAGS: frozenset[str] = frozenset({"-v", "-V"})


def _is_child_conversation(event: _Json) -> bool:
    """``True`` when the engine says this conversation is not the tree root."""
    context = event.get("context") or {}
    conversation = context.get("conversation") if isinstance(context, dict) else None
    if not isinstance(conversation, dict):
        return False
    return conversation.get("is_root") is False


def coordinator_only(
    *,
    root_only: bool = True,
    allow_tools: list[str] | tuple[str, ...] | None = None,
    allowed_commands: list[str] | tuple[str, ...] | None = ("command", "which", "type"),
    deny_reason: str = "Coordinator-only seat: mutating work is delegated to sub-agents.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Keep a coordinator seat read-only (dogfood 2026-09-03 P2-9).

    The orchestrator's job is to dispatch, read and judge; in the dogfood run it
    edited files and ran mutating shell commands itself, which no policy on
    the worker seats could see. This policy denies the write/edit/process-start
    tools outright and allows a shell call only when every invocation is a
    verified read (the same structural allowlist ``blast_radius`` trusts) or
    one of *allowed_commands* — where ``command`` is admitted only as
    ``command -v`` / ``command -V`` lookups.

    :param root_only: Apply only to the tree root (the coordinator seat). A
        bundle's guardrails govern every session created under its agent id —
        the workers included — so without this the policy would also deny the
        sub-agents the coordinator delegates to. ``False`` applies it everywhere.
    :param allow_tools: Extra tool names never denied here (e.g. a receipt tool).
    :param allowed_commands: Command basenames admitted in shell calls beyond
        the structural read allowlist.
    :param deny_reason: Prefix of every DENY reason.
    :returns: A V0 evaluator ``fn(event, config)``.
    """
    allowed_tools = frozenset(str(name) for name in (allow_tools or ()))
    allowed_cmds = frozenset(str(name) for name in (allowed_commands or ()))

    def _shell_verdict(command: str) -> _Json:
        # `command -v x` / `command -V x` only look a program up; the wrapper is
        # otherwise unwrapped by the resolver, so the lookup form is recognised on
        # the raw segment before resolution.
        remaining: list[str] = []
        for segment in split_command_segments(command):
            try:
                tokens = shlex.split(segment)
            except ValueError:
                tokens = []
            if (
                len(tokens) >= 2
                and posixpath.basename(tokens[0]) == "command"
                and tokens[1] in _COMMAND_LOOKUP_FLAGS
            ):
                continue
            remaining.append(segment)
        if not remaining:
            return _ALLOW
        invocations = [inv for segment in remaining for inv in _resolve_invocations(segment)]
        if not invocations:
            return _decision("DENY", f"{deny_reason} The shell command could not be parsed.")
        for inv in invocations:
            if inv.used_sudo or inv.unresolved or inv.had_env_prefix:
                return _decision(
                    "DENY",
                    f"{deny_reason} Shell invocation uses sudo, an ENV= prefix or an "
                    "unresolvable command; a coordinator only runs plain read commands.",
                )
            if not inv.tokens:
                continue
            base = posixpath.basename(inv.tokens[0])
            if base in allowed_cmds or _is_recognized_safe(inv.tokens):
                continue
            return _decision(
                "DENY",
                f"{deny_reason} `{base}` is not a recognized read-only command; "
                "dispatch the change to a sub-agent via sys_session_send.",
            )
        return _ALLOW

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        if event.get("type") != "tool_call":
            return _ALLOW
        if root_only and _is_child_conversation(event):
            return _ALLOW
        data = event.get("data")
        name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(name, str) or name in allowed_tools:
            return _ALLOW
        if name in _COORDINATOR_MUTATING_TOOLS:
            return _decision(
                "DENY",
                f"{deny_reason} {name} mutates the workspace; dispatch the change to a "
                "sub-agent via sys_session_send.",
            )
        if name in _SHELL_TOOLS:
            args = data.get("arguments") if isinstance(data, dict) else None
            command = args.get("command") if isinstance(args, dict) else None
            if not isinstance(command, str):
                return _decision("DENY", f"{deny_reason} Shell call without a command string.")
            return _shell_verdict(command)
        return _ALLOW

    return _evaluate


def _budget_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_RB_CALLS_KEY = "runtime_budget.tool_calls"
_RB_STARTED_KEY = "runtime_budget.started_at"


def runtime_budget(
    *,
    max_tool_calls: int | None = None,
    max_wall_seconds: float | None = None,
    max_tool_calls_per_turn: int | None = None,
    max_turn_seconds: float | None = None,
    max_total_tokens: float | None = None,
    max_cost_usd: float | None = None,
    final_tools: list[str] | tuple[str, ...] | None = ("delivery_receipt",),
    action: str = "DENY",
    deny_reason: str = "Runtime budget exhausted.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Enforce a real runtime budget on tool calls (dogfood 2026-09-03 P2-8).

    The QA worker's budget lived only in its prompt; it ran 40 minutes past
    it. The runner stamps ``turn_tool_calls`` and ``turn_elapsed_s`` into
    ``session_state`` for every tool call, and the engine supplies
    ``context.usage`` (tokens, cost). Once any configured ceiling is passed,
    every tool except *final_tools* returns *action* with a reason naming the
    breach, so the only move left is the final report.

    :param max_tool_calls: Tool calls allowed over the whole session (task).
        Counted by this policy itself in ``session_state`` (persisted by the
        engine), so it needs no cooperation from the caller.
    :param max_wall_seconds: Wall-clock seconds allowed since the session's
        first tool call (stamped into ``session_state`` on that call).
    :param max_tool_calls_per_turn: Tool calls allowed in one turn (needs the
        runner gate's ``turn_tool_calls`` stamp; server-side dispatch has none).
    :param max_turn_seconds: Wall-clock seconds allowed in one turn (same stamp).
    :param max_total_tokens: Session token ceiling (``usage.total_tokens``).
    :param max_cost_usd: Session cost ceiling (``usage.total_cost_usd``).
    :param final_tools: Tools still allowed after a breach.
    :param action: ``"DENY"`` or ``"ASK"`` once a ceiling is passed.
    :param deny_reason: Prefix of the decision reason.
    :returns: A V0 evaluator ``fn(event, config)``.
    """
    finals = frozenset(str(name) for name in (final_tools or ()))
    verdict = action if action in ("DENY", "ASK") else "DENY"

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        name = data.get("name") if isinstance(data, dict) else None
        state = event.get("session_state") or {}
        # Count this call and stamp the task clock — the update lands even
        # when the verdict is ALLOW (or the call is a final tool).
        import time as _time

        prior_calls = _budget_number(state.get(_RB_CALLS_KEY)) or 0.0
        session_calls = int(prior_calls) + 1
        started_at = _budget_number(state.get(_RB_STARTED_KEY))
        now = _time.time()
        updates: list[_Json] = [
            {"key": _RB_CALLS_KEY, "action": "set", "value": session_calls},
        ]
        if started_at is None:
            started_at = now
            updates.append({"key": _RB_STARTED_KEY, "action": "set", "value": now})
        if isinstance(name, str) and name in finals:
            return {"result": "ALLOW", "state_updates": updates}
        context = event.get("context") or {}
        usage = context.get("usage") or {}
        breaches: list[str] = []
        if max_tool_calls is not None and session_calls > max_tool_calls:
            breaches.append(f"tool calls this session {session_calls} > {max_tool_calls}")
        session_elapsed = now - started_at
        if max_wall_seconds is not None and session_elapsed > max_wall_seconds:
            breaches.append(
                f"session wall time {int(session_elapsed)}s > {int(max_wall_seconds)}s"
            )
        calls = _budget_number(state.get("turn_tool_calls"))
        if (
            max_tool_calls_per_turn is not None
            and calls is not None
            and calls > max_tool_calls_per_turn
        ):
            breaches.append(f"tool calls this turn {int(calls)} > {max_tool_calls_per_turn}")
        elapsed = _budget_number(state.get("turn_elapsed_s"))
        if max_turn_seconds is not None and elapsed is not None and elapsed > max_turn_seconds:
            breaches.append(f"turn wall time {int(elapsed)}s > {int(max_turn_seconds)}s")
        tokens = _budget_number(usage.get("total_tokens"))
        if tokens is None:
            in_tok = _budget_number(usage.get("input_tokens"))
            out_tok = _budget_number(usage.get("output_tokens"))
            if in_tok is not None or out_tok is not None:
                tokens = (in_tok or 0.0) + (out_tok or 0.0)
        if max_total_tokens is not None and tokens is not None and tokens > max_total_tokens:
            breaches.append(f"session tokens {int(tokens)} > {int(max_total_tokens)}")
        cost = _budget_number(usage.get("total_cost_usd"))
        if max_cost_usd is not None and cost is not None and cost > max_cost_usd:
            breaches.append(f"session cost ${cost:.2f} > ${max_cost_usd:.2f}")
        if not breaches:
            return {"result": "ALLOW", "state_updates": updates}
        allowed = ", ".join(sorted(finals)) if finals else "none"
        decision = _decision(
            verdict,
            f"{deny_reason} " + "; ".join(breaches) + f". Only {allowed} remain allowed: "
            "write the final report now.",
        )
        decision["state_updates"] = updates
        return decision

    return _evaluate


POLICY_REGISTRY: list[dict[str, object]] = [
    {
        "handler": "omnigent.policies.builtins.orchestration.coordinator_only",
        "kind": "factory",
        "name": "Coordinator-Only Seat",
        "description": "Denies write/edit/process-start tools and any shell command that is "
        "not a verified read, so an orchestrator dispatches changes to sub-agents instead of "
        "making them itself. Applies to the tree root only unless root_only is false.",
        "params_schema": {
            "type": "object",
            "properties": {
                "root_only": {"type": "boolean", "default": True},
                "allow_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Tool names never denied by this policy.",
                },
                "allowed_commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command basenames admitted in shell calls beyond the "
                    "structural read allowlist (command is admitted only as command -v).",
                    "default": ["command", "which", "type"],
                },
                "deny_reason": {"type": "string"},
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.runtime_budget",
        "kind": "factory",
        "name": "Runtime Budget",
        "description": "Once a per-turn tool-call or wall-time ceiling, or a session token or "
        "cost ceiling, is passed, every tool except the listed final tools is denied (or "
        "asked), forcing the final report.",
        "params_schema": {
            "type": "object",
            "properties": {
                "root_only_note": {
                    "type": "string",
                    "description": "(informational) counters live in session_state per session.",
                },
                "max_tool_calls": {"type": "integer", "minimum": 1},
                "max_wall_seconds": {"type": "number", "minimum": 1},
                "max_tool_calls_per_turn": {"type": "integer", "minimum": 1},
                "max_turn_seconds": {"type": "number", "minimum": 1},
                "max_total_tokens": {"type": "number", "minimum": 1},
                "max_cost_usd": {"type": "number", "minimum": 0},
                "final_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["delivery_receipt"],
                },
                "action": {"type": "string", "enum": ["DENY", "ASK"], "default": "DENY"},
                "deny_reason": {"type": "string"},
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.blast_radius",
        "kind": "factory",
        "name": "Block Dangerous Shell Commands",
        "description": "Allows safe shell commands, applies a configurable ASK or DENY action "
        "to recoverable risky commands, and always denies catastrophic commands such as "
        "force-push or rm -rf /. Supports Omnigent, Claude/Codex, Cursor, Pi, Hermes, and Goose.",
        "params_schema": {
            "type": "object",
            "properties": {
                "gate_pushes": {
                    "type": "boolean",
                    "description": "Controls recoverable risky commands such as ordinary pushes, "
                    "scoped recursive deletes, PR merges, and deployments. True applies "
                    "risky_action; false allows them without prompting. Catastrophic commands "
                    "are always denied.",
                    "default": True,
                },
                "risky_action": {
                    "type": "string",
                    "enum": ["ASK", "DENY"],
                    "description": "Action when gate_pushes is true: ASK prompts the user before "
                    "running the command; DENY blocks it immediately. This setting never "
                    "weakens catastrophic-command denial.",
                    "default": "ASK",
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Message shown when the policy returns DENY, including "
                    "catastrophic commands and recoverable commands blocked by "
                    "risky_action=DENY.",
                    "default": "Blocked by the blast-radius policy.",
                },
                "autonomous_mode": {
                    "type": "boolean",
                    "description": "True auto-approves a command once every part of it is "
                    "recognized as a safe read: a bare (no path, no shell metacharacters, no "
                    "ENV=value prefix) invocation of a whitelisted read-only tool "
                    "(ls/cat/grep-family), a whitelisted-flag git read subcommand "
                    "(status/log/diff/worktree-list/etc), or whitelisted-flag "
                    "find/yq/sort/uniq/date/hostname "
                    "— without prompting, verified by command structure instead of raw text so "
                    "a safe command's own arguments cannot trigger a false ASK/DENY. awk/sed "
                    "(their script text can write files or run shell commands) and npm "
                    "test/run/pytest (execute a script/test body this policy cannot see) are "
                    "never recognized safe, regardless of arguments. Conversely, a command that "
                    "is NOT recognized as safe and that nothing else already flagged (e.g. npm "
                    "install, a redirection like `printf ... > ~/.ssh/authorized_keys`, a "
                    "shell wrapper nested past the parse-depth limit) also needs approval "
                    "instead of the default-allow fallthrough — autonomous mode never blindly "
                    "trusts an unverified command. It never weakens the catastrophic-command "
                    "DENY set, the sudo / unparseable-command floor, or risky_action for a "
                    "gate_pushes=False-exempted action.",
                    "default": False,
                },
                "trusted_commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Autonomous mode only. Leading argv tokens of the routine "
                    'commands this bundle vouches for, e.g. "git commit", "npm test", '
                    '"python -m pytest", "uv run pytest". A command whose every invocation '
                    "is either a recognized safe read or a bare invocation (no path in "
                    "argv[0], no shell metacharacter, no ENV=value prefix, no sudo, fully "
                    "parsed) starting with one of these prefixes is allowed instead of "
                    "falling through to approval. Structural guards apply regardless of "
                    "the entry: no interpreter inline code (python -c, node -e, unpinned "
                    "-m), no command runner without a pinned inner command, no discarding/"
                    "deleting/publishing subcommand or option in any spelling (git restore, "
                    "git stash clear, git checkout -- ., git branch -Dold, git switch -C, "
                    "docker compose down -v, npm publish), no tar/make/just option that "
                    "executes text, and no operand or attached option value outside the "
                    "working tree (absolute, ~ or .. paths, -t/etc). A prefix on a command "
                    "that executes project code (python, node, npm, pnpm, yarn, make, just, "
                    "pytest, cargo, go, uv, docker, ...) counts only when the session's OS "
                    "sandbox confines writes (os_env.sandbox.type linux_bwrap or "
                    "darwin_seatbelt); without one those commands need approval, because "
                    "the agent can edit the script and then run it. Never lifts the "
                    "catastrophic DENY set, the sudo/unparseable floor or a risky_action "
                    "verdict; entries naming a shell, rm, sudo, a command runner, a "
                    "fetch-and-run launcher (npx, uvx, pipx) or a script language are "
                    "rejected when the policy loads.",
                    "default": [],
                },
                "project_grants": {
                    "type": ["string", "array", "null"],
                    "description": "Where to read the session's durable project grants "
                    "from: a dotted resolver path (normally "
                    "omnigent.runtime.project_grants.grants_from_event, which reads the "
                    "project's mirrored grants out of the event's session_state), or a "
                    "fixed list of grant records. A grant names the repos and command "
                    "prefixes a project pre-approved, who granted it, why, and a "
                    "mandatory expiry of at most 30 days. It is consulted only where "
                    "this policy would otherwise ask about a recoverable outward command "
                    "or an autonomous-mode command nothing vouched for; it never lifts "
                    "the catastrophic DENY set or the sudo/unparseable floor, and a "
                    "force-push or remote-branch deletion can neither be written into a "
                    "grant nor covered by one.",
                    "default": None,
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.spawn_bounds",
        "kind": "factory",
        "name": "Limit Sub-Agent Dispatches Per Turn",
        "description": "Limits the number of sub-agent dispatches per turn "
        "to prevent runaway fan-out",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.headless_subagent_purpose_guard",
        "kind": "factory",
        "name": "Require Purpose on Sub-Agent Dispatches",
        "description": "Requires every sub-agent dispatch to declare a purpose "
        "(implement, review, explore, search)",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.worktree_guard",
        "kind": "factory",
        "name": "Restrict Writes to Git Worktree",
        "description": "Blocks file writes (sys_os_write/edit, Claude/Codex native "
        "Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) outside the worker's "
        "git worktree to prevent cross-branch contamination",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.read_only_os",
        "kind": "factory",
        "name": "Report-Only (Deny File Writes)",
        "description": "Denies every file-mutating tool (sys_os_write/edit, Claude/Codex "
        "native Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) so a "
        "report-only agent can read and run shell but never change code",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.path_confined_writes",
        "kind": "factory",
        "name": "Confine File Writes to a Path Allowlist",
        "description": "Denies supported explicit-path write/edit tool calls outside anchored "
        "real-path prefixes. Reads, shell calls, and multi-path patch payloads are untouched.",
        "params_schema": {
            "type": "object",
            "properties": {
                "allowed_prefixes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Anchored path prefixes writes may target; '~' is expanded.",
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Message shown when a write is denied.",
                    "default": "File writes are confined to an explicit path allowlist.",
                },
            },
            "required": ["allowed_prefixes"],
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.secret_file_access",
        "kind": "factory",
        "name": "Gate Access to Credential Files",
        "description": "Asks (or denies) before a shell command or a file-read tool "
        "touches credential material - SSH keys, cloud credential files, .env, "
        ".netrc, kube/docker configs and the like. Pre-execution counterpart to the "
        "after-the-fact sensitive-read audit; default action is ask, since reading a "
        ".env file is ordinary in some workflows.",
        "params_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["ask", "deny"],
                    "description": "Whether a credential access is sent for approval "
                    "or blocked outright.",
                    "default": "ask",
                },
                "extra_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional path markers to treat as credential "
                    "material for this deployment.",
                },
                "allowed_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Markers that carve out a known-safe file, e.g. "
                    "'.env.example'.",
                },
                "shell_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Shell tools whose command argument is inspected "
                    "(default: every harness's).",
                },
                "read_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "File-read tools whose path argument is inspected.",
                },
            },
        },
    },
]
