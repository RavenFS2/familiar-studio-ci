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

# Executable-file suffixes stripped when reducing an ``argv[0]`` to its command
# NAME (see :func:`normalize_command_name`). A Windows shell resolves
# ``rm.exe`` / ``git.cmd`` / ``cmd.exe`` to the same command as the bare word,
# so a classifier that compares the raw token misses ``/bin/rm.exe -rf /`` and
# ``C:\\Windows\\System32\\rm.exe``. Only Windows executable extensions are
# stripped — never ``.sh`` / ``.py`` (``deploy.sh`` is not the command
# ``deploy``).
_EXECUTABLE_SUFFIXES: tuple[str, ...] = (".exe", ".com", ".bat", ".cmd")


def normalize_command_name(token: str) -> str:
    """
    Reduce a command token to a case-folded basename for classification.

    Splits off any directory prefix on BOTH separators (``/`` and ``\\``) so a
    POSIX path (``/bin/rm``), a Windows path (``C:\\Windows\\System32\\rm.exe``)
    and a bare word (``rm``) all reduce to the same name; lowercases the result
    (Windows command names are case-insensitive, and a case-sensitive
    ``argv[0] == "rm"`` check let ``RM -rf /`` sail past the gate); and strips a
    trailing Windows executable suffix (:data:`_EXECUTABLE_SUFFIXES`) so
    ``rm.exe`` classifies as ``rm``. Used by every ``argv[0]`` comparison in the
    blast-radius classifiers and by shell-wrapper head detection.

    :param token: A single command token, e.g. ``"C:\\Windows\\System32\\RM.EXE"``.
    :returns: The normalized command name, e.g. ``"rm"``.
    """
    base = re.split(r"[/\\]", token)[-1].lower()
    for suffix in _EXECUTABLE_SUFFIXES:
        if base.endswith(suffix) and len(base) > len(suffix):
            return base[: -len(suffix)]
    return base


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
#
# ``busybox`` is a wrapper of exactly this shape: ``busybox <applet> [args…]``
# runs the applet as its own command (``busybox rm -rf /`` IS ``rm -rf /``,
# ``busybox sh -c '…'`` IS ``sh -c '…'``), so skipping the ``busybox`` word
# leaves the real applet invocation to be classified — otherwise ``argv[0]``
# is ``busybox`` and every applet slips past the gate.
CMD_WRAPPERS: frozenset[str] = frozenset({"nohup", "busybox"})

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

# Windows command interpreters that run an inner command the same way a POSIX
# shell does: ``cmd /c <cmd>`` and PowerShell's ``-Command`` run a command
# string, so their inner command must be unwrapped and re-parsed or
# ``cmd /c rm -rf /`` / ``powershell -Command rm -rf /`` slip past a gate that
# denies the bare form. Matched after :func:`normalize_command_name`, so
# ``cmd.exe`` / ``powershell.exe`` count too. PowerShell's ``-EncodedCommand``
# (base64) is deliberately NOT decoded — its payload is opaque, so it is left
# flag-and-all to fall through to the unresolved / needs-escalation path.
_CMD_INTERPRETERS: frozenset[str] = frozenset({"cmd"})
_POWERSHELL_INTERPRETERS: frozenset[str] = frozenset({"powershell", "pwsh"})
# PowerShell flags (and their unambiguous abbreviations) that introduce a
# command STRING to run — the inner command is re-parsed like a shell ``-c``.
_POWERSHELL_COMMAND_FLAGS: frozenset[str] = frozenset({"-command", "-c"})
# PowerShell flags (and abbreviations) that carry an OPAQUE base64 payload;
# left flag-and-all so the invocation resolves as unresolved rather than being
# silently allowed. ``-e``/``-en``/``-enc``/…/``-encodedcommand`` and ``-ec``
# are all EncodedCommand; none collide with ``-ex…`` (ExecutionPolicy).
_POWERSHELL_ENCODED_FLAGS: frozenset[str] = frozenset({"-e", "-en", "-ec", "-encodedcommand"})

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
_SCRIPT_STRING_LITERAL = re.compile(r"'((?:\\.|[^'\\\n])*)'|\"((?:\\.|[^\"\\\n])*)\"")


def command_basename(token: str) -> str:
    """Return the normalized command name for *token*.

    Kept as a thin alias of :func:`normalize_command_name` so both spellings used
    across the classifiers share ONE normalization (basename on either separator,
    case-folded, Windows executable suffix stripped).  A case-sensitive basename
    let ``RM -rf /`` past the gate, so the case-folding form is the only one.
    """
    return normalize_command_name(token)


def inline_script_body(tokens: list[str]) -> str | None:
    """
    Return the inline script an interpreter invocation carries, if any.

    :param tokens: Real invocation tokens, e.g. ``["python3", "-c", "…"]``.
    :returns: The script text, or ``None`` when this is not an inline-script
        interpreter invocation (or carries no script operand).
    """
    if not tokens:
        return None
    word = normalize_command_name(tokens[0])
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
            # Preserve ordinary escapes (``\n``, ``\xNN``) as data, but peel
            # the quote/backslash escapes needed to carry a quoted shell
            # command inside the surrounding language string literal.
            candidates.append(re.sub(r"\\(['\"\\])", r"\1", literal))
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


# Commands whose heredoc body is written out verbatim rather than executed.
_HEREDOC_SINK_COMMANDS: frozenset[str] = frozenset({"cat", "tee"})


def _literal_heredoc_data_spans(text: str) -> list[tuple[int, int]]:
    """
    Locate heredoc bodies that are pure DATA and must not be scanned.

    A body qualifies only when BOTH hold:

    * the delimiter is quoted (``<<'EOF'`` / ``<<"EOF"``), which is how the
      shell is told to expand nothing inside the body — a backtick or ``$()``
      in there is literal text, not a command the shell runs; and
    * the introducing line is a plain write-out — its first real word is
      ``cat`` or ``tee`` and it contains no pipe — so the body's destination is
      a file, not an interpreter's stdin.

    Both halves matter. ``cat <<'EOF' | bash`` has a literal delimiter yet the
    body IS executed, so the pipe disqualifies it; ``cat <<EOF > f`` writes a
    file yet the shell DOES expand substitutions while writing, so the
    unquoted delimiter disqualifies it. Only the intersection is inert.

    Without this, writing a review verdict or a design note containing a
    markdown code span (``the installer must never call `git push --force` ``)
    made the parser lift that text out as a real command and the blast-radius
    policy refused the write — four times in one day of unattended runs
    (2026-09-06). The terminator line itself is left intact so heredoc
    consumption still finds it.

    :param text: The full command text.
    :returns: ``(start, end)`` character spans of body text to blank out,
        newlines excluded, in ascending order.
    """
    spans: list[tuple[int, int]] = []
    length = len(text)
    line_start = 0
    while line_start <= length:
        line_end = text.find("\n", line_start)
        if line_end == -1:
            line_end = length
        line = text[line_start:line_end]
        delimiters = _quoted_heredoc_delimiters(line)
        if delimiters and _is_plain_write_out(line):
            index = line_end + 1
            for delimiter in delimiters:
                while index <= length:
                    body_end = text.find("\n", index)
                    if body_end == -1:
                        body_end = length
                    if text[index:body_end].strip() == delimiter:
                        index = body_end + 1
                        break
                    if body_end > index:
                        spans.append((index, body_end))
                    if body_end >= length:
                        index = length + 1
                        break
                    index = body_end + 1
            line_start = index
            continue
        line_start = line_end + 1
    return spans


def _quoted_heredoc_delimiters(line: str) -> list[str]:
    """
    Return the quoted heredoc delimiters opened on *line*, in order.

    Only quoted introducers count: an unquoted ``<<EOF`` still expands inside
    the body, so its body is not inert data.

    :param line: One physical line of a command.
    :returns: Delimiter words for ``<<'X'`` / ``<<"X"`` introducers; empty when
        the line opens none, or opens any unquoted one (which disqualifies the
        whole line — the bodies interleave and we do not try to mask a subset).
    """
    delimiters: list[str] = []
    i, n = 0, len(line)
    in_single = False
    in_double = False
    while i < n:
        ch = line[i]
        if not in_single and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double and ch == "<" and line.startswith("<<", i):
            cursor = i + 2
            if cursor < n and line[cursor] == "-":
                cursor += 1
            while cursor < n and line[cursor] in " \t":
                cursor += 1
            if cursor < n and line[cursor] in "'\"":
                quote = line[cursor]
                end = line.find(quote, cursor + 1)
                if end == -1:
                    return []
                delimiters.append(line[cursor + 1 : end])
                i = end + 1
                continue
            # An unquoted (expanding) heredoc on this line: not inert data.
            return []
        i += 1
    return delimiters


def _heredoc_command_fragment(line: str) -> str:
    """
    Return just the command that owns the heredoc on *line*.

    A line often runs several commands in sequence before the write-out
    (``cd repo && git status --porcelain | head -3; cat > f <<'EOF'``). Only
    the last of them owns the body, so judging the whole line made an
    unrelated pipe earlier in the sequence disqualify the write and the policy
    refused an ordinary file write (2026-09-07). Sequencing operators
    (``;``/``&&``/``||``/``&``) end the previous command; a pipe does NOT,
    because a pipe means data still flows into what follows.

    :param line: The introducing line of one or more heredocs.
    :returns: The trailing fragment that introduces the heredoc, or ``""``
        when the line opens none.
    """
    index = line.find("<<")
    if index == -1:
        return ""
    head = line[:index]
    cut = 0
    for operator in ("&&", "||", ";", "&"):
        position = head.rfind(operator)
        if position != -1:
            cut = max(cut, position + len(operator))
    return line[cut:]


def _is_plain_write_out(line: str) -> bool:
    """
    Whether the heredoc on *line* is only written out to a file.

    :param line: The introducing line of one or more heredocs.
    :returns: ``True`` when the heredoc's own command (see
        :func:`_heredoc_command_fragment`) has no pipe and its first real word
        is a known sink (:data:`_HEREDOC_SINK_COMMANDS`); anything else — an
        interpreter, a pipeline, an unrecognized command — keeps its body under
        the scan.
    """
    fragment = _heredoc_command_fragment(line)
    if not fragment or "|" in fragment:
        return False
    for word in fragment.split():
        if "=" in word and not word.startswith(("-", "<", ">")):
            continue  # leading ENV=value assignment
        return word in _HEREDOC_SINK_COMMANDS
    return False


# Interpreters that read their script from stdin: a heredoc handed to one of
# these is a program the shell RUNS, not a file it writes.
_STDIN_SHELL_INTERPRETERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})


def _all_heredoc_delimiters(line: str) -> list[str]:
    """
    Return every heredoc delimiter opened on *line*, quoted or not.

    :func:`_quoted_heredoc_delimiters` answers a different question — which
    bodies are inert data — and deliberately bails out on an unquoted
    introducer. An interpreter runs its body either way (``bash <<EOF`` merely
    expands it first), so the interpreter scan needs all of them.

    :param line: One physical line of a command.
    :returns: Delimiter words in the order their heredocs are opened.
    """
    delimiters: list[str] = []
    index, length = 0, len(line)
    in_single = in_double = False
    while index < length:
        char = line[index]
        if not in_single and char == "\\" and index + 1 < length:
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
            index += 1
            continue
        if char == '"' and not in_single:
            in_double = not in_double
            index += 1
            continue
        if not in_single and not in_double and line.startswith("<<", index):
            if line.startswith("<<<", index):
                index += 3
                continue
            end, delimiter = _read_heredoc_delimiter(line, index)
            if not delimiter:
                index += 2
                continue
            delimiters.append(delimiter)
            index = end
            continue
        index += 1
    return delimiters


def _sink_command_word(fragment: str) -> str:
    """
    Return the basename of the command a fragment actually invokes.

    Leading ``ENV=value`` assignments, a leading ``env`` wrapper and its flags
    are skipped, and a directory prefix or ``.exe`` suffix is stripped, so
    ``env -i PATH=/bin /usr/bin/bash`` reads as ``bash``.

    :param fragment: One command fragment (no sequencing operators).
    :returns: Lowercase command basename, or ``""`` when none is found.
    """
    words = fragment.split()
    while words:
        word = words.pop(0)
        if "=" in word and not word.startswith(("-", "<", ">")):
            continue
        if word.startswith("-"):
            continue
        base = word.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base == "env":
            continue
        return base
    return ""


def _heredoc_feeds_a_shell(line: str) -> bool:
    """
    Whether the heredoc introduced on *line* is executed by a shell.

    Two forms qualify: the interpreter owns the heredoc directly
    (``bash <<'EOF'``), or the body is piped into one (``cat <<'EOF' | bash``)
    — in the pipeline case the last stage is what runs it.

    :param line: The introducing line of one or more heredocs.
    :returns: ``True`` when the body is shell code that must be gated.
    """
    fragment = _heredoc_command_fragment(line)
    if not fragment:
        return False
    stage = fragment.rsplit("|", 1)[-1] if "|" in fragment else fragment
    return _sink_command_word(stage) in _STDIN_SHELL_INTERPRETERS


def _interpreter_heredoc_bodies(command: str) -> list[str]:
    """
    Return heredoc bodies that a shell executes, as command text.

    Every other stage treats a heredoc body as data: it is appended to the
    segment for the text scan but never split into commands, because splitting
    a written-out script invents commands nobody ran. That is right for
    ``cat > f <<'EOF'`` and wrong for ``bash <<'EOF'``, where the body IS the
    program — ``rm -rf /`` in there evaluated to a bare ALLOW, a hole that
    predated the heredoc-data work and was carried as a strict xfail until now
    (2026-09-07). Only POSIX shells count: a ``python3 - <<'PY'`` body is not
    shell, and splitting it on newlines produces flag-shaped "commands" that
    :func:`is_unresolved_invocation` escalates to a human, which is how an
    earlier attempt at this turned routine script writes into approval
    prompts.

    :param command: The raw shell command string.
    :returns: Body texts to be parsed as commands in their own right.
    """
    bodies: list[str] = []
    length = len(command)
    line_start = 0
    while line_start <= length:
        line_end = command.find("\n", line_start)
        if line_end == -1:
            line_end = length
        line = command[line_start:line_end]
        delimiters = _all_heredoc_delimiters(line)
        if not delimiters:
            line_start = line_end + 1
            continue
        executed = _heredoc_feeds_a_shell(line)
        index = line_end + 1
        for delimiter in delimiters:
            collected: list[str] = []
            while index <= length:
                body_end = command.find("\n", index)
                if body_end == -1:
                    body_end = length
                if command[index:body_end].strip() == delimiter:
                    index = body_end + 1
                    break
                collected.append(command[index:body_end])
                if body_end >= length:
                    index = length + 1
                    break
                index = body_end + 1
            if executed and collected:
                bodies.append("\n".join(collected))
        line_start = index
    return bodies


def _blank_literal_heredoc_data(command: str) -> str:
    """
    Replace inert heredoc body text with spaces, preserving offsets and lines.

    :param command: The raw shell command string.
    :returns: *command* with :func:`_literal_heredoc_data_spans` blanked, so
        every later stage (substitution extraction, operator splitting, the
        DENY/ASK text scan) sees the write-out but not the file's contents.
    """
    spans = _literal_heredoc_data_spans(command)
    if not spans:
        return command
    chars = list(command)
    for start, end in spans:
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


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
    # A heredoc body handed to a shell is a program that runs, so it must be
    # parsed as commands too — collect those bodies before the blanking below
    # hides body text from the later stages.
    executed_bodies = _interpreter_heredoc_bodies(command)
    # A literal heredoc written straight to a file is the file's contents, not
    # commands — blank it before anything looks for substitutions or operators.
    command = _blank_literal_heredoc_data(command)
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
    for body in executed_bodies:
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


def _consume_heredoc_bodies(text: str, index: int, pending: list[str], buf: list[str]) -> int:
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
        word = normalize_command_name(token)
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


def _unwrap_cmd(tokens: list[str]) -> str | None:
    """
    Return the inner command of a ``cmd /c`` / ``cmd /k`` invocation.

    ``cmd`` runs the command string following its ``/c`` (run and exit) or
    ``/k`` (run and stay) switch; the switch also spells with a dash on some
    ports (``-c``). Everything after the switch is the command, re-joined for
    re-parsing.

    :param tokens: Real invocation tokens headed by ``cmd`` / ``cmd.exe``.
    :returns: The inner command string, or ``None`` when no run-switch is present.
    """
    for index, token in enumerate(tokens[1:], start=1):
        if token.lower() in ("/c", "/k", "-c", "-k"):
            inner = " ".join(tokens[index + 1 :]).strip()
            return inner or None
    return None


def _unwrap_powershell(tokens: list[str]) -> str | None:
    """
    Return the inner command of a ``powershell`` / ``pwsh`` invocation.

    A ``-Command`` (or ``-c``) flag introduces a command string to run, which is
    re-parsed like a shell ``-c`` body. An ``-EncodedCommand`` (base64) payload
    is opaque and is deliberately NOT decoded: the flag and its argument are
    returned verbatim so the caller re-parses a segment whose head is a bare
    flag — :func:`is_unresolved_invocation` then marks it unresolved and the
    policy escalates rather than silently allowing it. Other PowerShell flags
    (``-NoProfile``, ``-ExecutionPolicy Bypass``, …) are skipped while scanning
    for the command flag.

    :param tokens: Real invocation tokens headed by ``powershell`` / ``pwsh``.
    :returns: The inner command string (or the opaque flag+payload) to re-parse,
        or ``None`` when nothing follows.
    """
    index = 1
    while index < len(tokens):
        flag = tokens[index].lower()
        if flag in _POWERSHELL_COMMAND_FLAGS:
            inner = " ".join(tokens[index + 1 :]).strip()
            return inner or None
        if flag in _POWERSHELL_ENCODED_FLAGS or flag.startswith("-enc"):
            # Opaque base64 — return flag-and-all so it resolves as unresolved.
            opaque = " ".join(tokens[index:]).strip()
            return opaque or None
        index += 1
    # No explicit command flag: PowerShell would treat the remaining words as a
    # command to run, so re-parse them.
    rest = " ".join(tokens[1:]).strip()
    return rest or None


def unwrap_shell_command(tokens: list[str]) -> str | None:
    """
    Return the inner command string of a shell-interpreter / ``eval`` wrapper.

    ``env -S '<cmd>'`` counts as one: coreutils splits the string into words and
    runs it, so it is a command interpreter wearing an option flag. Without
    unwrapping it, the string is consumed as an ordinary flag value and the
    segment yields no command at all — a silent ALLOW of whatever it hides.
    The Windows interpreters ``cmd`` (``/c``) and ``powershell`` / ``pwsh``
    (``-Command``) count too — see :func:`_unwrap_cmd` / :func:`_unwrap_powershell`.

    :param tokens: Real invocation tokens (env-prefixes / wrappers already
        stripped), e.g. ``["bash", "-c", "git push origin main"]``,
        ``["eval", "git", "push"]`` or ``["env", "-S", "git push origin main"]``.
    :returns: The wrapped command string to re-parse, or ``None`` when *tokens*
        is not a shell-interpreter / ``eval`` / ``env -S`` / ``cmd`` /
        ``powershell`` invocation.
    """
    head = normalize_command_name(tokens[0])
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
    if head in _CMD_INTERPRETERS:
        return _unwrap_cmd(tokens)
    if head in _POWERSHELL_INTERPRETERS:
        return _unwrap_powershell(tokens)
    return None
