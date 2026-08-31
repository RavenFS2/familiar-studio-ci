"""Bounds and blast-radius policies for the coding orchestrator.

Each public function is a :class:`FunctionPolicy` *factory*: it takes the
YAML ``factory_params`` as keyword arguments and returns an evaluator
callable ``fn(event[, config]) -> {"result": ..., "reason": ...}``.
The evaluators run runner-side at tool dispatch
(``omnigent/runner/policy.py``) and add no server routes.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_TOOLS,
    inline_script_body,
    inline_script_command_candidates,
    is_unresolved_invocation,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)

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

# Recursive-force ``rm`` of one of these (the directory itself) is catastrophic.
_RM_CRITICAL_DIRS: frozenset[str] = frozenset(
    {
        "/",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/var",
        "/boot",
        "/root",
        "/home",
        "/opt",
        "/dev",
        "/proc",
        "/sys",
    }
)
# Recursive-force ``rm`` of a path UNDER one of these system dirs is also
# catastrophic (system files). ``/home`` / ``/opt`` / ``/root`` are excluded: a
# path under them is scoped/recoverable and is gated at the ASK tier instead.
_RM_SYSTEM_PARENTS: frozenset[str] = frozenset(
    {"/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/boot", "/dev", "/proc", "/sys"}
)
_GIT_GLOBAL_VALUE_OPTS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_PUSH_SHORT_VALUE_OPTS: frozenset[str] = frozenset({"o"})
_SHELL_TOOLS: frozenset[str] = SHELL_TOOLS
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
        "grep",
        "help",
        "version",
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
        if (tok.startswith("-") or tok in ("!", "(", ")")) and tok not in _FIND_SAFE_FLAGS:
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
        ``--ext-diff``, ``--textconv``, fails closed), or ``worktree list``
        specifically (``worktree add``/``remove``/``move``/``prune`` mutate
        the worktree set on disk and are NOT safe here). ``False`` for a
        bare ``git`` with no subcommand.
    """
    if len(tokens) <= 1:
        return False
    sub = tokens[1]
    if sub == "worktree":
        return len(tokens) > 2 and tokens[2] == "list"
    if sub not in _SAFE_GIT_SUBCOMMANDS:
        return False
    for tok in tokens[2:]:
        if not tok.startswith("-"):
            continue
        if tok in _GIT_SAFE_FLAGS or tok.startswith(_GIT_SAFE_FLAG_PREFIXES):
            continue
        if re.fullmatch(r"-\d+", tok):  # `-5` etc. — a plain numeric commit-count limit.
            continue
        return False
    return True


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


def _tokenize(segment: str) -> list[str]:
    """
    Tokenize one shell segment, falling back to a whitespace split.

    :param segment: A single statement's text, e.g. ``"rm -rf /etc"``.
    :returns: shlex tokens, or a naive whitespace split when the segment has
        unbalanced quoting (``shlex.split`` cannot be classified further, but
        we should not raise out of a policy evaluator over malformed input).
    """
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
            )
        ]
    invocations: list[_Invocation] = []
    for segment in split_command_segments(command):
        tokens = _tokenize(segment)
        if not tokens:
            continue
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
            tok.rsplit("/", 1)[-1] == "sudo" for tok in stripped_prefix
        )
        had_env_prefix = _inherited_env_prefix or any(
            _ENV_ASSIGNMENT_RE.fullmatch(tok) for tok in stripped_prefix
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
                )
            )
            continue
        inner = unwrap_shell_command(real)
        if inner is not None:
            invocations.extend(
                _resolve_invocations(
                    inner,
                    _depth=_depth + 1,
                    _inherited_sudo=used_sudo,
                    _inherited_env_prefix=had_env_prefix,
                )
            )
            continue
        invocations.append(
            _Invocation(
                tokens=real,
                text=_matchable_text(tokens),
                unresolved=False,
                used_sudo=used_sudo,
                had_env_prefix=had_env_prefix,
            )
        )
    return invocations


def _rm_target_is_catastrophic(target: str) -> bool:
    """
    Whether ``rm -rf`` of *target* would be catastrophic / irreversible.

    Catastrophic = root, the whole home dir, a top-level critical dir itself
    (:data:`_RM_CRITICAL_DIRS`), or any path under a system dir
    (:data:`_RM_SYSTEM_PARENTS`, e.g. ``/etc/...``). A scoped path under
    ``/home`` / ``/opt`` / ``/tmp`` or a relative path is NOT catastrophic here
    (recoverable / the worker's own tree) — those fall to the ASK tier.

    :param target: A single tokenized ``rm`` argument, e.g. ``"/etc"``,
        ``"~"``, ``"build"``.
    :returns: ``True`` if deleting *target* recursively is catastrophic.
    """
    norm = target.rstrip("/") or "/"
    if norm in ("~", "$HOME", "${HOME}"):
        return True
    if target == "/*" or target.startswith("/*"):
        return True
    if norm in _RM_CRITICAL_DIRS:
        return True
    if target.startswith("/"):
        top = "/" + target.lstrip("/").split("/", 1)[0]
        if top in _RM_SYSTEM_PARENTS:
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
    if not argv or argv[0] != "rm":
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
        elif tok == "--recursive":
            recursive = True
        elif tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            recursive = recursive or "r" in tok[1:] or "R" in tok[1:]
        elif not tok.startswith("-"):
            targets.append(tok)
    if not recursive:
        return None
    return "DENY" if any(_rm_target_is_catastrophic(t) for t in targets) else "ASK"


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
    if not argv or argv[0] != "git":
        return None
    j = 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if j >= len(argv) or argv[j] != "push":
        return None
    for tok in argv[j + 1 :]:
        if tok.startswith("--force") or tok in ("--delete", "--mirror", "--prune"):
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
    if not argv or argv[0] != "git":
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
            if _rm_severity(real) == "DENY" or _push_severity(real) == "DENY":
                return True
    return False


def blast_radius(
    *,
    gate_pushes: bool = True,
    risky_action: str = "ASK",
    deny_reason: str = "Blocked by the blast-radius policy.",
    autonomous_mode: bool = False,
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
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    :raises ValueError: If ``risky_action`` is not ``"ASK"`` or ``"DENY"``.
    """
    normalized_risky_action = risky_action.strip().upper()
    if normalized_risky_action not in {"ASK", "DENY"}:
        raise ValueError(
            f"blast_radius: risky_action must be 'ASK' or 'DENY', got {risky_action!r}"
        )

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
        args = _tool_call(event, _SHELL_TOOLS)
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

        needs_escalation = False  # sudo or unparseable — floor of `risky_action`, always.
        recognized_safe = bool(invocations)  # every invocation is a verified-safe read (or no-op).
        severities: set[str] = set()
        for inv in invocations:
            # `inv.unresolved` (a genuine parse failure) escalates; an empty,
            # NOT-unresolved invocation is a harmless no-op (a bare
            # env-assignment segment) and does neither.
            if inv.used_sudo or inv.unresolved:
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
            if inv.used_sudo or inv.unresolved or inv.had_env_prefix or not_safe:
                recognized_safe = False
            if inv.tokens:
                # rm + git push/fetch are classified by flag/refspec-robust
                # helpers (a regex missed split/long rm flags, root children,
                # and force/delete refspecs).
                sev = (
                    _rm_severity(inv.tokens)
                    or _push_severity(inv.tokens)
                    or _fetch_severity(inv.tokens)
                )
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
            reason = (
                "High-blast-radius command needs approval"
                if normalized_risky_action == "ASK"
                else deny_reason
            )
            return _decision(normalized_risky_action, f"{reason}: {command!r}")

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

    # Match Omnigent built-in OS write/edit, Claude/Codex native Write/Edit
    # (surfaced via the PreToolUse hook), and Pi's native lowercase
    # write/edit (surfaced via the pi ``tool_call`` hook). Pi uses the same
    # ``path`` argument key as the Omnigent tools, so no Pi-specific arg
    # branch is needed below.
    _write_tools = {"sys_os_write", "sys_os_edit", "Write", "Edit", "MultiEdit", "write", "edit"}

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
        # Omnigent tools use ``path``; Claude native tools use ``file_path``.
        path = args.get("path") or args.get("file_path")
        if not isinstance(path, str):
            return _ALLOW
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
    ``Write`` / ``Edit`` / ``MultiEdit`` aliases. Reads, searches, and shell
    commands are left untouched — pair with :func:`blast_radius` to also bound
    shell blast radius. Use on agents whose contract is to investigate and
    report, never to change code (e.g. a security reviewer and its read-only
    sub-agents): unlike prompt discipline alone, an accidental ``sys_os_edit``
    is refused at the policy layer.

    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning DENY for any
        write/edit tool call, ALLOW otherwise.
    """

    # Match Omnigent built-in OS write/edit, Claude/Codex native Write/Edit/
    # MultiEdit, and Pi's native lowercase write/edit — the same tool set
    # worktree_guard gates, so the two write policies stay in lockstep.
    write_tools = {
        "sys_os_write",
        "sys_os_edit",
        "Write",
        "Edit",
        "MultiEdit",
        "write",
        "edit",
    }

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


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = [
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
        "Write/Edit, and Pi native write/edit) outside the worker's git worktree to "
        "prevent cross-branch contamination",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.read_only_os",
        "kind": "factory",
        "name": "Report-Only (Deny File Writes)",
        "description": "Denies every file-mutating tool (sys_os_write/edit, Claude/Codex "
        "native Write/Edit/MultiEdit, and Pi native write/edit) so a report-only agent "
        "can read and run shell but never change code",
    },
]
