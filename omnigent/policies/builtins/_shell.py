"""Generic shell-command parsing shared by built-in shell-surface policies.

Built-in policies that gate the OS shell tool (``github`` for git/gh remote
operations, ``working_dir`` for directory / worktree switches) all face the
same problem: a single ``sys_os_shell`` ``command`` string can chain several
commands (``a && b ; c``), prefix them with env-assignments or wrappers
(``sudo``, ``env``, ``VAR=x``), and hide the real command inside a shell
interpreter (``bash -c "<cmd>"``, ``env -S "<cmd>"``) or ``eval``. A policy that only looked at
the first token would be trivially bypassable.

This module factors out the *generic* primitives for breaking a command into
its individual real invocations. It is deliberately policy-agnostic — it does
not know about git, directories, or any domain; each policy composes these
primitives with its own classification and decision logic (including its own
handling of un-tokenizable segments, which differs per policy).
"""

from __future__ import annotations

import re

# Every harness's shell / terminal tool, all of which surface the command as a
# string ``command`` argument. This is the default gated surface for every
# shell-surface policy — a policy that defaults to a narrower set is silently
# inert on the harnesses it omits, which is the least-safe default for a
# security gate. Keep in sync with the per-harness tool-name families in
# ``safety.py`` (which maps the same seven for ``ask_on_os_tools``).
SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "sys_os_shell",  # Omnigent built-in (SDK harnesses)
        "Bash",  # Claude Code / Codex native
        "bash",  # pi / opencode native
        "Shell",  # Cursor
        "terminal",  # Hermes
        "developer__shell",  # Goose
        "shell",  # codex in-process harness (commandExecution observed tool)
    }
)

# Leading tokens to skip when finding the real command in a segment — command
# wrappers that take the real command as their trailing arguments and accept no
# options of their own, so the wrapper word is simply skipped
# (``nohup git push`` → ``git push``). A wrapper with options belongs in
# :data:`_FLAG_WRAPPERS` instead: skipping only its word would leave a flag as
# the apparent command and let the real invocation slip past the gate.
CMD_WRAPPERS: frozenset[str] = frozenset({"nohup"})

# Wrappers that carry their OWN option flags (and, for ``timeout``, a leading
# duration positional) before the real command. Skipping only the wrapper word
# (as for ``CMD_WRAPPERS``) would leave a flag or the duration as the apparent
# command and let the real ``git push`` slip past the gate
# (GHSA-7mqg-cx4g-x2rf). Each entry maps the wrapper to the set of its option
# flags that consume a SEPARATE following value token (``nice -n 10`` /
# ``stdbuf -o L`` / ``timeout -s KILL`` / ``sudo -u root`` / ``env -u VAR``);
# combined forms (``-n10`` / ``-oL`` / ``--signal=KILL`` / ``--unset=VAR``) are
# a single token and need no entry. An end-of-options ``--`` needs no entry
# either — it is consumed as a valueless flag, leaving the command next.
_FLAG_WRAPPERS: dict[str, frozenset[str]] = {
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "setsid": frozenset(),
    # ``sudo -u root git push`` / ``env -i git push`` / ``command -p git push``
    # / ``time -p git push`` / ``exec -a name git push`` all put a flag where a
    # bare-word skip expects the command.
    "sudo": frozenset(
        {
            "-a",
            "--auth-type",  # BSD: authentication type (takes a value)
            "-c",
            "--login-class",  # BSD: login class (takes a value)
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-g",
            "--group",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-R",
            "--chroot",
            "-r",
            "--role",
            "-T",
            "--command-timeout",
            "-t",
            "--type",
            "-U",
            "--other-user",
            "-u",
            "--user",
        }
    ),
    # ``-S`` takes a value like the rest, but that value is a command string —
    # see :data:`_ENV_SPLIT_STRING_FLAGS`, which captures it instead of skipping.
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "command": frozenset(),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "exec": frozenset({"-a"}),
}

# ``env -S '<cmd>'`` / ``env --split-string='<cmd>'`` do not merely pass a value
# to ``env`` — coreutils splits the string into words and RUNS it, making ``env``
# a command interpreter like ``sh -c``. Treating ``-S`` as an ordinary value flag
# would swallow the whole command as the flag's value and leave NO tokens to
# classify, so the segment would abstain → ALLOW (and with no tokens, not even
# :func:`is_unresolved_invocation` could catch it). Its value is therefore
# *captured* rather than skipped, and re-parsed via :func:`unwrap_shell_command`.
_ENV_SPLIT_STRING_FLAGS: frozenset[str] = frozenset({"-S", "--split-string"})

# Flag-wrappers that ALSO consume a leading positional (a duration) after their
# own flags: ``timeout 5m git push`` / ``timeout -s KILL 5m git push``.
_DURATION_WRAPPERS: frozenset[str] = frozenset({"timeout"})

# Shell interpreters that run a command string passed via ``-c`` (or, for
# ``eval``, as positional words). Their inner command is parsed recursively so
# ``bash -c "git push …"`` is gated like a bare ``git push …`` rather than
# slipping past detection. Matched on the basename so ``/bin/bash`` counts too.
SHELL_INTERPRETERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

# Matches the ``-c`` command-string flag of a shell interpreter, whether bare
# (``-c``) or bundled with other single-char flags (``-lc`` login, ``-ic``
# interactive, ``-xc`` trace). bash/sh still read the command from the next
# operand in every such form, so ``bash -lc "git push …"`` must unwrap like
# ``bash -c "git push …"`` rather than slip past as unrecognized.
_INTERPRETER_C_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*$")

# Non-shell interpreters that run an inline script passed via a flag. Unlike
# :data:`SHELL_INTERPRETERS`, their script body is NOT shell and must never be
# re-parsed as shell — doing so is what produced spurious "unresolved" segments
# for ordinary multi-line scripts. The body is still worth a NARROW look,
# because the single most common way to run a shell command from such a script
# is to pass a string literal to ``os.system`` / ``subprocess`` / ``execSync`` /
# ``system``, and a catastrophic command hidden that way would otherwise sail
# past a gate that denies it in bare form.
#
# Mapped to the flags that carry the script. ``python3.12``-style versioned
# basenames are matched by :func:`inline_script_body` on the ``python`` prefix.
INLINE_SCRIPT_INTERPRETERS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "nodejs": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
}

# String literals inside an inline script — the shapes that actually carry a
# shell command in practice (``os.system('rm -rf /')``).
_SCRIPT_STRING_LITERAL = re.compile(r"'([^'\n]*)'|\"([^\"\n]*)\"")


def inline_script_body(tokens: list[str]) -> str | None:
    """
    Return the inline script an interpreter invocation carries, if any.

    :param tokens: Real invocation tokens, e.g. ``["python3", "-c", "…"]``.
    :returns: The script text, or ``None`` when this is not an inline-script
        interpreter invocation (or carries no script operand).
    """
    if not tokens:
        return None
    word = tokens[0].rsplit("/", 1)[-1]
    flags = INLINE_SCRIPT_INTERPRETERS.get(word)
    if flags is None and word.startswith("python"):
        flags = INLINE_SCRIPT_INTERPRETERS["python"]
    if flags is None:
        return None
    for index, token in enumerate(tokens[1:], start=1):
        if token in flags and index + 1 < len(tokens):
            return tokens[index + 1]
    return None


def inline_script_command_candidates(body: str) -> list[str]:
    """
    Pull the plausible shell-command strings out of an inline script body.

    Returns the string literals appearing in *body*, which is where a script
    that shells out puts the command. This is deliberately shallow: it catches
    a literal ``'rm -rf /'``, not a command assembled at runtime
    (``'rm' + ' -rf /'``) or one fed through a variable. It raises the cost of
    carelessness, and does not pretend to stop a determined bypass — an
    interpreter runs arbitrary code by definition.

    :param body: The inline script text.
    :returns: String literals found in *body*, outermost quoting removed.
    """
    candidates: list[str] = []
    for match in _SCRIPT_STRING_LITERAL.finditer(body):
        literal = match.group(1) if match.group(1) is not None else match.group(2)
        if literal and literal.strip():
            candidates.append(literal)
    return candidates


# Guard against pathological nesting (``bash -c "bash -c …"``).
MAX_SHELL_NESTING = 4


def _extract_command_substitutions(command: str) -> tuple[str, list[str]]:
    """
    Pull command-substitution / process-substitution bodies out of a command.

    Handles ``$(...)``, backticks, and process substitution (``<(...)`` /
    ``>(...)``) — all four hide a command the shell actually *runs*: a
    substitution's output is interpolated, and a process substitution's is
    wired up as a readable/writable file. ``x=$(git push <url>)`` executes the
    push even though the outer token looks like a plain env-assignment that
    :func:`real_invocation_tokens` would skip, and ``cat <(rm -rf /)`` runs
    ``rm -rf /`` even though the visible command is a harmless ``cat``. To gate
    either, the body must be parsed as a command in its own right
    (GHSA-7mqg-cx4g-x2rf).

    Single-quoted text is left alone: unlike double quotes, single quotes
    suppress ``$()``/backtick/process-substitution expansion in the shell, so
    ``echo 'literal $(rm -rf /) text'`` never runs anything — treating it as a
    substitution body would gate inert text and could false-DENY a harmless
    command. Double-quoted text is still scanned (the shell still expands
    ``$()``/backticks inside double quotes).

    Quote tracking is backslash-aware: outside single quotes, a backslash
    escapes the following character (including an escaped ``\"``) without
    toggling any quote state. Without this, ``echo "a\"b'c $(rm -rf /) d'"``
    mis-tracks the escaped ``\"`` as a REAL closing double-quote, which then
    makes the real ``'`` right after it look like it OPENS a single-quoted
    region — and a ``$(...)`` immediately after THAT is (wrongly) treated as
    inert single-quoted text and never extracted, even though real ``bash``
    never actually left the original double-quoted string (double quotes do
    not suppress command substitution) and DOES run the substitution. A
    single mis-tracked escape can therefore suppress extraction of a
    genuinely-executing substitution — a missed gate, not merely an extra
    ignored segment.

    :param command: The raw shell command string.
    :returns: ``(outer, bodies)`` — *outer* is *command* with each substitution
        replaced by a space (so the residue, e.g. ``x=``, parses harmlessly),
        and *bodies* is the list of inner command strings to parse separately.
        ``$(...)`` / ``<(...)`` / ``>(...)`` are matched with balanced-paren
        scanning so nested substitutions are captured whole; backticks are
        treated as non-nesting.
    """
    bodies: list[str] = []
    out: list[str] = []
    i, n = 0, len(command)
    in_single = False
    in_double = False
    while i < n:
        ch = command[i]
        if not in_single and ch == "\\" and i + 1 < n:
            # Outside single quotes, a backslash escapes the next character —
            # copy the pair through untouched without letting it toggle any
            # quote state (see the escaped-``\"`` note above) or be mistaken
            # for a substitution marker itself.
            out.append(ch)
            out.append(command[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and command[i + 1] == "(":
            depth, j = 1, i + 2
            while j < n and depth > 0:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            bodies.append(command[i + 2 : j])
            out.append(" ")
            i = j + 1
            continue
        if not in_single and ch in "<>" and i + 1 < n and command[i + 1] == "(":
            depth, j = 1, i + 2
            while j < n and depth > 0:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            bodies.append(command[i + 2 : j])
            out.append(" ")
            i = j + 1
            continue
        if not in_single and ch == "`":
            j = command.find("`", i + 1)
            if j == -1:
                out.append(ch)
                i += 1
                continue
            bodies.append(command[i + 1 : j])
            out.append(" ")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), bodies


def split_command_segments(command: str) -> list[str]:
    """
    Split a shell command on chaining operators into individual segments.

    Splits on ``&&``, ``||``, ``;``, ``|``, a single ``&`` (the background
    operator, also a command separator), and newlines so that
    ``git add . && git push`` is evaluated as two segments. The ``&&``
    alternative is matched before the single-``&`` character class, so a
    ``&&`` is consumed whole rather than split into two empty halves.
    Command / process substitutions (``$(...)`` / backticks / ``<(...)`` /
    ``>(...)``) are pulled out first and their bodies appended as their own
    segments, so a command hidden inside one (``x=$(git push <url>)``,
    ``cat <(rm -rf /)``) is still gated. This is a naive split that does not
    honor the chaining operators (``&&``/``|``/``;``/``&``) appearing inside
    quotes — acceptable because the commands these policies gate do not embed
    these operators in quoted args in practice, and a mis-split only ever
    produces an extra ignored segment. Substitution extraction itself IS
    quote-aware (see :func:`_extract_command_substitutions`): a substitution
    marker inside single quotes is inert shell text, not a real substitution.

    Splitting on a lone ``&`` matters for the gate: without it, a benign
    leading command could hide a gated one behind a background operator
    (``echo hi & git push`` would be one un-split segment whose head is
    ``echo``, slipping the ``git push`` past detection).

    :param command: The raw shell command string, e.g.
        ``"cd /repo && npm test"``.
    :returns: List of trimmed, non-empty segments, e.g.
        ``["cd /repo", "npm test"]``.
    """
    outer, bodies = _extract_command_substitutions(command)
    parts = _split_on_unquoted_operators(outer)
    if parts is None:
        # Unbalanced quoting: the scan cannot tell text from code, so fall
        # back to the naive split rather than swallowing the rest of the line
        # as one "quoted" run — a mis-split is noisy, but a swallowed
        # operator could hide a gated command behind it.
        parts = re.split(r"&&|\|\||[;|\n&]", outer)
    segments = [seg.strip() for seg in parts if seg.strip()]
    for body in bodies:
        segments.extend(split_command_segments(body))
    return segments


def _read_heredoc_delimiter(text: str, index: int) -> tuple[int, str]:
    """
    Read a heredoc introducer starting at ``<<`` and return its delimiter.

    Handles ``<< EOF``, ``<<EOF``, the tab-stripping ``<<- EOF``, and a quoted
    delimiter (``<< 'EOF'`` / ``<< "EOF"``), which is how a body is marked as
    literal — exactly the form used to write a script file.

    :param text: The full command text.
    :param index: Offset of the ``<<``.
    :returns: ``(offset just past the delimiter, delimiter word)``; the word is
        empty when nothing delimiter-shaped follows, in which case the caller
        treats the ``<<`` as ordinary text.
    """
    cursor = index + 2
    length = len(text)
    if cursor < length and text[cursor] == "-":
        cursor += 1
    while cursor < length and text[cursor] in " \t":
        cursor += 1
    if cursor >= length:
        return cursor, ""
    if text[cursor] in ("'", '"'):
        quote = text[cursor]
        end = text.find(quote, cursor + 1)
        if end == -1:
            return cursor, ""
        return end + 1, text[cursor + 1 : end]
    start = cursor
    while cursor < length and (text[cursor].isalnum() or text[cursor] in "_-."):
        cursor += 1
    return cursor, text[start:cursor]


def _consume_heredoc_bodies(
    text: str, index: int, pending: list[str], buf: list[str]
) -> int:
    """
    Swallow the bodies of the heredocs opened on the line just ended.

    A heredoc body is DATA — the text of a file being written, most often a
    script. Splitting it on shell operators invents commands that were never
    run: a Python line reading ``'-i', 'in.mkv',`` becomes a "command" whose
    first token is a dash, which :func:`is_unresolved_invocation` reads as an
    unresolvable wrapper flag and escalates to a human. Writing a script with
    ``cat << 'EOF' > file.py`` therefore demanded approval every single time.

    The body is appended to the current segment rather than dropped, so the
    invocation keeps its full text for the DENY scan while contributing no
    invented commands of its own.

    :param text: The full command text.
    :param index: Offset just past the newline ending the introducing line.
    :param pending: Delimiters opened on that line, in order; emptied here.
    :param buf: Current segment buffer, appended to in place.
    :returns: Offset just past the last consumed body.
    """
    length = len(text)
    while pending:
        delimiter = pending.pop(0)
        is_last = not pending
        while index < length:
            line_end = text.find("\n", index)
            if line_end == -1:
                line_end = length
            line = text[index:line_end]
            buf.append(line)
            # ``<<-`` allows the terminator to be indented with tabs; plain
            # ``<<`` does not, but accepting a stripped match costs nothing
            # here and misreading the end only re-splits text already treated
            # as data.
            terminated = line.strip() == delimiter
            if terminated and is_last:
                # Stop ON the newline, not past it. That newline ends the
                # heredoc and separates it from whatever follows; consuming it
                # here would glue the next command onto this segment and hide
                # it from the gate — a ``git push`` after a heredoc did exactly
                # that until this returned one character earlier.
                index = line_end
                break
            if line_end < length:
                buf.append("\n")
            index = line_end + 1 if line_end < length else length
            if terminated:
                break
    return index


def _split_on_unquoted_operators(text: str) -> list[str] | None:
    """
    Split on chaining operators that are OUTSIDE quotes.

    Quote-awareness is not cosmetic here. A quoted operand may legitimately
    contain newlines and dashes — most commonly an inline interpreter script
    (``python3 -c "…"``) whose body spans lines and lists flag-shaped
    arguments::

        python3 -c "
        cmd = [ffmpeg, '-y', '-ss', '00:00:05.5',
               '-i', 'in.mkv']
        "

    Splitting that on raw newlines yields segments whose first token is
    ``'-i'``, which :func:`is_unresolved_invocation` correctly reads as an
    unresolvable wrapper flag — so a perfectly ordinary command is escalated
    to a human. The old naive split was documented as safe because "a
    mis-split only ever produces an extra ignored segment"; that stopped
    being true once an unresolved segment became a hard ASK floor, and the
    result was an approval prompt for routine multi-line scripts.

    Splitting inside quotes was also right only by accident:
    ``bash -c "git add . && git push"`` was previously torn into
    ``bash -c "git add .`` and ``git push"``, gating the push by luck rather
    than by the interpreter unwrapping meant to handle it.

    Backslash escapes are honored outside quotes and inside double quotes,
    where the shell honors them; inside single quotes everything is literal.

    :param text: One command line with substitutions already extracted.
    :returns: Segments split on unquoted ``&&`` / ``||`` / ``;`` / ``|`` /
        ``&`` / newline, or ``None`` when a quote is left open (the caller
        falls back to the naive split).
    """
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    pending_heredocs: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote is None:
            if char == "\\" and index + 1 < length:
                buf.append(char)
                buf.append(text[index + 1])
                index += 2
                continue
            if char in ("'", '"'):
                quote = char
                buf.append(char)
                index += 1
                continue
            if text.startswith("<<", index) and not text.startswith("<<<", index):
                # A heredoc introducer. Its BODY is data, not commands, so
                # record the delimiter now and swallow the body when the line
                # ends — see _consume_heredoc_bodies.
                end, delimiter = _read_heredoc_delimiter(text, index)
                buf.append(text[index:end])
                if delimiter:
                    pending_heredocs.append(delimiter)
                index = end
                continue
            if char == "\n" and pending_heredocs:
                buf.append(char)
                index = _consume_heredoc_bodies(text, index + 1, pending_heredocs, buf)
                continue
            if text.startswith("&&", index) or text.startswith("||", index):
                parts.append("".join(buf))
                buf = []
                index += 2
                continue
            if char in ";|&\n":
                parts.append("".join(buf))
                buf = []
                index += 1
                continue
            buf.append(char)
            index += 1
            continue
        # Inside a quoted run.
        if char == "\\" and quote == '"' and index + 1 < length:
            buf.append(char)
            buf.append(text[index + 1])
            index += 2
            continue
        if char == quote:
            quote = None
        buf.append(char)
        index += 1
    if quote is not None:
        return None
    parts.append("".join(buf))
    return parts


def real_invocation_tokens(tokens: list[str]) -> list[str]:
    """
    Drop leading env-assignments and command wrappers to reach the real argv.

    Wrappers are matched on the basename, so an absolute path (``/usr/bin/sudo
    -u root git push``) is stripped like the bare word — otherwise the path
    token would be left as the apparent command and the push would slip past
    the gate exactly as an unmodelled wrapper flag would.

    An ``env -S '<cmd>'`` wrapper is left in place instead of stripped: its
    string is a command to re-parse, which is :func:`unwrap_shell_command`'s
    job, not a value to skip over.

    :param tokens: shlex-split tokens of one segment, e.g.
        ``["sudo", "GIT_SSH=x", "git", "push"]`` or
        ``["timeout", "-s", "KILL", "5m", "git", "push"]``.
    :returns: Tokens starting at the real command (``["git", "push"]``), or
        empty when nothing remains.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        word = token.rsplit("/", 1)[-1]
        if word in CMD_WRAPPERS or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            index += 1
            continue
        if word in _FLAG_WRAPPERS:
            next_index, split_string = _skip_flag_wrapper_args(
                tokens,
                index + 1,
                value_flags=_FLAG_WRAPPERS[word],
                has_duration=word in _DURATION_WRAPPERS,
                capture_flags=_ENV_SPLIT_STRING_FLAGS if word == "env" else frozenset(),
            )
            if split_string is not None:
                # ``env -S`` RUNS the captured string — stop at the wrapper so
                # the caller unwraps and re-parses it rather than losing the
                # command into a consumed flag value.
                break
            index = next_index
            continue
        break
    return tokens[index:]


def is_unresolved_invocation(tokens: list[str]) -> bool:
    """
    Whether :func:`real_invocation_tokens` failed to reach a real command.

    A leading ``-`` means the head is still an option belonging to some wrapper
    whose flags this module does not model, so the segment's real command was
    never reached. Treating that as "not a gated command" is what let
    ``sudo -u root git push`` slip past the gate, so each policy must instead
    route it through its own un-parseable handling (ASK / the configured
    action) — the same fail-safe it applies to a segment ``shlex`` cannot
    tokenize. This is the backstop for :data:`_FLAG_WRAPPERS` being an
    enumeration that can fall behind a new wrapper.

    :param tokens: The output of :func:`real_invocation_tokens`, e.g.
        ``["-u", "root", "git", "push"]``.
    :returns: ``True`` when the head is an option rather than a command.
    """
    return bool(tokens) and tokens[0].startswith("-")


def _skip_flag_wrapper_args(
    tokens: list[str],
    index: int,
    *,
    value_flags: frozenset[str],
    has_duration: bool,
    capture_flags: frozenset[str] = frozenset(),
) -> tuple[int, str | None]:
    """
    Skip a flag-wrapper's own option flags (and its duration positional).

    Given the index just past a :data:`_FLAG_WRAPPERS` word, advance over any
    leading option flags — consuming a following value token for a separate-token
    *value_flag* (``-s KILL``) — and then, for a duration wrapper, the single
    required duration positional, leaving *index* at the real command.

    Short options bundle (``sudo -nu root``, ``env -iu FOO``), so a value-taking
    option is matched against each character of a single-dash token rather than
    only against the whole token. Its value is a separate token only when the
    option is the bundle's LAST character; otherwise the rest of the token is
    the attached value (``nice -n10`` / ``stdbuf -oL``) and nothing further is
    consumed. Only the first value-taking option of a bundle is modelled, which
    is the only form ``getopt`` itself can honor — a value option that is not
    last ends the bundle by taking the remainder as its value.

    :param tokens: The full token list of the segment.
    :param index: Index of the first token after the wrapper word.
    :param value_flags: The wrapper's flags that consume a separate value token.
    :param has_duration: Whether the wrapper takes a leading duration positional
        (``timeout``).
    :param capture_flags: Flags whose value is a *command string* to re-parse
        rather than an opaque value to skip (:data:`_ENV_SPLIT_STRING_FLAGS`).
    :returns: ``(index, captured)`` — the index of the wrapped command's first
        token, and the value of a *capture_flags* option when one was present
        (else ``None``).
    """
    captured: str | None = None
    while index < len(tokens) and tokens[index].startswith("-"):
        flag = tokens[index]
        index += 1
        if flag.startswith("--"):
            # Long options take a separate value only in the ``--flag value``
            # form; ``--flag=value`` is a single token needing no lookahead.
            name, equals, attached = flag.partition("=")
            if name in capture_flags:
                captured = attached if equals else _value_at(tokens, index)
            if flag in value_flags and index < len(tokens):
                index += 1
            continue
        bundle = flag[1:]
        position = next(
            (pos for pos, opt in enumerate(bundle) if f"-{opt}" in value_flags),
            None,
        )
        if position is None:
            continue
        is_last = position == len(bundle) - 1
        if f"-{bundle[position]}" in capture_flags:
            captured = _value_at(tokens, index) if is_last else bundle[position + 1 :]
        if is_last and index < len(tokens):
            index += 1
    if has_duration and index < len(tokens):
        index += 1
    return index, captured


def _value_at(tokens: list[str], index: int) -> str | None:
    """
    Return ``tokens[index]``, or ``None`` when the option's value is missing.

    :param tokens: The full token list of the segment.
    :param index: Index of the token holding an option's separate value.
    :returns: The value token, or ``None`` past the end (``env -S`` with no
        string runs nothing, so there is nothing to re-parse).
    """
    return tokens[index] if index < len(tokens) else None


def unwrap_shell_command(tokens: list[str]) -> str | None:
    """
    Return the inner command string of a shell-interpreter / ``eval`` wrapper.

    ``env -S '<cmd>'`` counts as one: coreutils splits the string into words and
    runs it, so it is a command interpreter wearing an option flag. Without
    unwrapping it, the string is consumed as an ordinary flag value and the
    segment yields no command at all — a silent ALLOW of whatever it hides.

    :param tokens: Real invocation tokens (env-prefixes / wrappers already
        stripped), e.g. ``["bash", "-c", "git push origin main"]``,
        ``["eval", "git", "push"]`` or ``["env", "-S", "git push origin main"]``.
    :returns: The wrapped command string to re-parse, or ``None`` when *tokens*
        is not a shell-interpreter / ``eval`` / ``env -S`` invocation.
    """
    head = tokens[0].rsplit("/", 1)[-1]
    if head == "env":
        _, split_string = _skip_flag_wrapper_args(
            tokens,
            1,
            value_flags=_FLAG_WRAPPERS["env"],
            has_duration=False,
            capture_flags=_ENV_SPLIT_STRING_FLAGS,
        )
        return split_string
    if head in SHELL_INTERPRETERS:
        for i, tok in enumerate(tokens):
            if _INTERPRETER_C_FLAG.fullmatch(tok) and i + 1 < len(tokens):
                return tokens[i + 1]
        return None
    if head == "eval":
        # ``eval`` runs its remaining words as a command (often a single quoted
        # string after shlex-splitting); rejoin them to re-parse.
        return " ".join(tokens[1:]) if len(tokens) > 1 else None
    return None
