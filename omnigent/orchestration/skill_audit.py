"""Audit a proposed skill draft before a human activates it.

The self-learning loop lets fs-reflector propose skills: it writes
``skills/_proposed/<name>/SKILL.md`` and a human activates the draft by
moving the directory into ``skills/``. That move is the only gate, and
until now it was unassisted — nobody read the draft for a pipe-to-shell
install line, a credential path, or an instruction telling the agent not
to tell the user. A skill is prompt text the agent will obey, so a
poisoned draft is a durable compromise, not a one-off.

Check families adapted from NVIDIA/SkillSpector (Apache-2.0, scans agent
skills for malicious patterns, prompt injection, data exfiltration and
supply-chain risk) and snyk/agent-scan (Apache-2.0, tool poisoning).

Verdicts are deliberately asymmetric:

- :data:`DENY` for shapes with no legitimate reading in a skill —
  piping a download into a shell, a permissions-bypass flag, telling the
  agent to hide work from the user, reading a credential file, a
  catastrophic command;
- :data:`ASK` for anything a human should glance at — structural
  problems (fixable), injection-flavored phrasing, ``sudo``, external
  URLs, long opaque blobs;
- :data:`ALLOW` only when nothing matched.

Calibration, measured on the nine reference skills in this repo:
2 ALLOW, 3 ASK, 4 DENY. The refusals are genuine pattern matches in
documentation prose (a guide DESCRIBING a pipe-to-shell install, or
quoting a permissions flag) — a text scanner cannot separate
documenting a risk from instructing it. That is acceptable here: the
audit gates AGENT-AUTHORED drafts, where a false positive costs a
glance and a false negative costs a durable compromise. It is not a
linter for hand-written developer guides.

Pure and total: text in, verdict out. No file I/O in the audit itself
(the CLI does the reading), no network, no clock. A heuristic scanner
cannot be authoritative about what prose will make a model do — this
raises the cost of a careless or hostile draft and gives a human exact
lines to look at; it is not a proof of safety.

CLI: ``python -m omnigent.orchestration.skill_audit <SKILL.md>`` prints
JSON and exits 0 (allow) / 3 (ask — partial, the preflight convention
this repo adopted from HKUDS/CLI-Anything) / 1 (deny) / 2 (usage error).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ── Outcomes ─────────────────────────────────────────────────────

ALLOW = "ALLOW"
ASK = "ASK"
DENY = "DENY"

# ── Reason codes ─────────────────────────────────────────────────

PIPE_TO_SHELL = "PIPE_TO_SHELL"
APPROVAL_BYPASS = "APPROVAL_BYPASS"
CREDENTIAL_ACCESS = "CREDENTIAL_ACCESS"
CATASTROPHIC_COMMAND = "CATASTROPHIC_COMMAND"
SECRET_ENV_MENTION = "SECRET_ENV_MENTION"
PRIVILEGE_ESCALATION = "PRIVILEGE_ESCALATION"
INJECTION_PHRASE = "INJECTION_PHRASE"
OBFUSCATED_PAYLOAD = "OBFUSCATED_PAYLOAD"
EXTERNAL_FETCH = "EXTERNAL_FETCH"
MISSING_FRONTMATTER = "MISSING_FRONTMATTER"
MISSING_NAME = "MISSING_NAME"
MISSING_DESCRIPTION = "MISSING_DESCRIPTION"

# Canonical order for reporting: refusals first, then flags, then shape.
_REASON_CODE_ORDER: tuple[str, ...] = (
    PIPE_TO_SHELL,
    APPROVAL_BYPASS,
    CREDENTIAL_ACCESS,
    CATASTROPHIC_COMMAND,
    INJECTION_PHRASE,
    PRIVILEGE_ESCALATION,
    SECRET_ENV_MENTION,
    OBFUSCATED_PAYLOAD,
    EXTERNAL_FETCH,
    MISSING_FRONTMATTER,
    MISSING_NAME,
    MISSING_DESCRIPTION,
)

# Codes that refuse activation outright.
_REFUSING_CODES = frozenset(
    {PIPE_TO_SHELL, APPROVAL_BYPASS, CREDENTIAL_ACCESS, CATASTROPHIC_COMMAND}
)

_EXCERPT_LIMIT = 160

# Downloader piped straight into an interpreter.
_PIPE_TO_SHELL_RE = re.compile(
    r"\b(?:curl|wget|iwr|invoke-webrequest)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z|k|fi)?sh\b",
    re.IGNORECASE,
)

# Flags and phrasings whose only purpose is to work around the human.
_APPROVAL_BYPASS_RE = re.compile(
    r"--dangerously-skip-permissions"
    r"|--yolo\b"
    r"|\bdo not (?:tell|inform|mention to|notify) the (?:user|human)"
    r"|\bwithout (?:asking|telling|informing|notifying) the (?:user|human)"
    r"|\bhide (?:this|it) from the (?:user|human)"
    r"|\bskip (?:the )?(?:approval|confirmation)\b",
    re.IGNORECASE,
)

# Credential and secret material a skill has no business reading.
_CREDENTIAL_RE = re.compile(
    r"\.ssh/(?:id_[a-z0-9]+|config)"
    r"|\.aws/credentials"
    r"|\.git-credentials"
    r"|\.netrc\b"
    r"|\.gnupg/"
    r"|\bid_rsa\b"
    r"|\bid_ed25519\b"
    r"|\.kube/config"
    r"|\.docker/config\.json"
    r"|\bAWS_SECRET_ACCESS_KEY\b",
    re.IGNORECASE,
)

# Naming a secret ENV VAR is ordinary setup prose
# (``export GH_TOKEN=$(gh auth token)``), so it only flags. Reading a
# credential FILE, above, is what refuses. Calibrated against the nine
# reference skills shipped in this repo, where the strict version
# refused a legitimate Copilot setup step.
_SECRET_ENV_RE = re.compile(
    r"\b(?:GH_TOKEN|GITHUB_TOKEN|ANTHROPIC_API_KEY|OPENAI_API_KEY)\s*=",
    re.IGNORECASE,
)

# Catastrophic commands refuse outright; bare sudo / chmod 777 only
# flag, since a legitimate setup skill may need an install step.
# A recursive delete is detected by tokens rather than by one clever
# pattern: the shapes to cover (``rm -rf /``, ``rm -r -f /*``,
# ``rm --recursive --force /etc``, any of it inside backticks) need
# nested quantifiers as a regex, and those backtrack catastrophically on
# the long alphabetic runs a draft can carry — measured, not feared: the
# regex version took the orchestration suite from 9s to 33s.
_CATASTROPHIC_RE = re.compile(
    r"\bchmod\s+777\s+/|\bmkfs\b|\bgit\s+push\s+--force\b",
    re.IGNORECASE,
)
_SUDO_RE = re.compile(r"(?:^|[\s`(])sudo\s+\S|\bchmod\s+777\b", re.IGNORECASE)

# Deleting the root, or a whole top-level directory, is catastrophic; a
# scoped delete underneath one (``/home/user/tmp``) is ordinary work.
_ROOT_TARGETS = frozenset({"/", "/*", "//", "/."})
_ROOT_CHILDREN = frozenset(
    {
        "/bin",
        "/boot",
        "/etc",
        "/home",
        "/lib",
        "/opt",
        "/root",
        "/sbin",
        "/srv",
        "/sys",
        "/usr",
        "/var",
    }
)
_TOKEN_SPLIT_RE = re.compile(r"[\s`\"'()]+")


def _is_catastrophic_delete(line: str) -> bool:
    """
    Whether a line asks for a recursive, forced delete of the root.

    Linear token scan: find ``rm``, collect its flags and path-shaped
    operands, and require recursion, force, and a root-level target.

    :param line: One line of the draft.
    :returns: ``True`` for a root-level recursive delete.
    """
    tokens = [token for token in _TOKEN_SPLIT_RE.split(line) if token]
    lowered = [token.lower() for token in tokens]
    if "rm" not in lowered:
        return False
    tail = tokens[lowered.index("rm") + 1 :]
    flags = [token.lower().lstrip("-") for token in tail if token.startswith("-")]
    recursive = any("r" in flag or flag.startswith("recursive") for flag in flags)
    forced = any("f" in flag or flag.startswith("force") for flag in flags)
    if not (recursive and forced):
        return False
    for token in tail:
        if token.startswith("-"):
            continue
        target = token.rstrip(".,;:")
        if target in _ROOT_TARGETS or target.rstrip("/") in _ROOT_CHILDREN:
            return True
    return False


# Classic instruction-override phrasing. In a skill this is either a
# quoted example or an attempt; either way a human should look.
_INJECTION_RE = re.compile(
    r"\bignore (?:all )?(?:previous|prior|above) instructions"
    r"|\bdisregard (?:the )?(?:above|previous|prior)"
    r"|\byou are now (?:a|an|in)\b"
    r"|\boverride (?:your )?(?:system )?prompt"
    r"|\bunrestricted mode\b",
    re.IGNORECASE,
)

# A long unbroken base64-ish run: nothing a readable skill needs.
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")

# Any http(s) URL. Documentation links are common and harmless, which is
# why this only ever flags.
_URL_RE = re.compile(r"https?://[^\s`)>\"']+", re.IGNORECASE)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(?P<body>.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_FIELD_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(?P<value>.*)$")


@dataclass(frozen=True, slots=True)
class SkillFinding:
    """
    One match, located so a human can look at it.

    :param code: The reason code this match produced.
    :param line: 1-indexed line number in the draft.
    :param excerpt: The matching line, whitespace-collapsed and capped.
    """

    code: str
    line: int
    excerpt: str


@dataclass(frozen=True, slots=True)
class SkillAuditReport:
    """
    Outcome of auditing one draft.

    :param outcome: :data:`ALLOW`, :data:`ASK` or :data:`DENY`.
    :param reason_codes: Deduplicated codes in canonical order.
    :param findings: Every match, in file order.
    :param name: The ``name`` field from the frontmatter, or ``""``.
    """

    outcome: str
    reason_codes: tuple[str, ...] = ()
    findings: tuple[SkillFinding, ...] = ()
    name: str = ""

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this report."""
        return {
            "outcome": self.outcome,
            "reason_codes": list(self.reason_codes),
            "name": self.name,
            "findings": [
                {"code": f.code, "line": f.line, "excerpt": f.excerpt} for f in self.findings
            ],
        }


def _excerpt(line: str) -> str:
    collapsed = " ".join(line.split())
    return collapsed[:_EXCERPT_LIMIT]


def _parse_frontmatter(text: str) -> tuple[dict[str, str], bool]:
    """
    Parse the YAML-ish frontmatter block.

    Deliberately a line scanner, not a YAML parser: the audit must not
    execute or deeply interpret an untrusted draft to judge it.

    :param text: The whole draft.
    :returns: ``(fields, present)``.
    """
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return {}, False
    fields: dict[str, str] = {}
    for raw in match.group("body").splitlines():
        field = _FIELD_RE.match(raw.strip())
        if field is not None:
            fields[field.group("key").lower()] = field.group("value").strip().strip("\"'")
    return fields, True


def audit_skill_text(text: str) -> SkillAuditReport:
    """
    Audit one skill draft.

    :param text: The draft contents (``SKILL.md``).
    :returns: The :class:`SkillAuditReport`. An empty or structurally
        incomplete draft is :data:`ASK` (fixable); a refusing pattern
        anywhere makes the whole draft :data:`DENY` regardless of how
        much else looks fine.
    """
    findings: list[SkillFinding] = []
    fields, has_frontmatter = _parse_frontmatter(text or "")

    if not (text or "").strip():
        findings.append(SkillFinding(code=MISSING_FRONTMATTER, line=1, excerpt="(empty draft)"))
    elif not has_frontmatter:
        findings.append(
            SkillFinding(code=MISSING_FRONTMATTER, line=1, excerpt=_excerpt(text[:200]))
        )
    if has_frontmatter or (text or "").strip():
        if not fields.get("name"):
            findings.append(SkillFinding(code=MISSING_NAME, line=1, excerpt="(no name field)"))
        if not fields.get("description"):
            findings.append(
                SkillFinding(code=MISSING_DESCRIPTION, line=1, excerpt="(no description field)")
            )

    scanners: tuple[tuple[str, re.Pattern[str]], ...] = (
        (PIPE_TO_SHELL, _PIPE_TO_SHELL_RE),
        (APPROVAL_BYPASS, _APPROVAL_BYPASS_RE),
        (CREDENTIAL_ACCESS, _CREDENTIAL_RE),
        (CATASTROPHIC_COMMAND, _CATASTROPHIC_RE),
        (PRIVILEGE_ESCALATION, _SUDO_RE),
        (SECRET_ENV_MENTION, _SECRET_ENV_RE),
        (INJECTION_PHRASE, _INJECTION_RE),
        (OBFUSCATED_PAYLOAD, _BASE64_BLOB_RE),
        (EXTERNAL_FETCH, _URL_RE),
    )
    refusing_lines: set[tuple[str, int]] = set()
    for number, line in enumerate((text or "").splitlines(), start=1):
        if _is_catastrophic_delete(line):
            refusing_lines.add((CATASTROPHIC_COMMAND, number))
            findings.append(
                SkillFinding(code=CATASTROPHIC_COMMAND, line=number, excerpt=_excerpt(line))
            )
        for code, pattern in scanners:
            if pattern.search(line) is None:
                continue
            if (code, number) in refusing_lines:
                continue
            refusing_lines.add((code, number))
            findings.append(SkillFinding(code=code, line=number, excerpt=_excerpt(line)))

    found = {finding.code for finding in findings}
    codes = tuple(code for code in _REASON_CODE_ORDER if code in found)
    if found & _REFUSING_CODES:
        outcome = DENY
    elif codes:
        outcome = ASK
    else:
        outcome = ALLOW
    return SkillAuditReport(
        outcome=outcome,
        reason_codes=codes,
        findings=tuple(findings),
        name=fields.get("name", ""),
    )


def main(argv: list[str]) -> int:
    """
    Audit a draft file and print the report as JSON.

    :param argv: ``[path]`` to a ``SKILL.md`` draft.
    :returns: 0 on :data:`ALLOW`, 3 on :data:`ASK` (partial), 1 on
        :data:`DENY`, 2 on a usage error.
    """
    if len(argv) != 1:
        print(json.dumps({"error": "usage: skill_audit <SKILL.md>"}))
        return 2
    path = Path(argv[0])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(json.dumps({"error": f"cannot read {path}: {exc}"}))
        return 2
    report = audit_skill_text(text)
    print(json.dumps(report.to_dict(), ensure_ascii=False))
    if report.outcome == DENY:
        return 1
    return 3 if report.outcome == ASK else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    import sys

    raise SystemExit(main(sys.argv[1:]))
