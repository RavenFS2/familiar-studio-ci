"""What kind of failure an acceptance check actually saw.

The problem, from real runs
---------------------------

Every failed acceptance check was recorded the same way, and the task
metric had exactly two buckets: ``runner_loss`` (the platform lost the
runner) and ``acceptance`` (everything else). "Everything else" then
carried, indistinguishably:

- a browser smoke that clicked a control before the data behind it
  finished loading;
- a command that tried to open a ``frontend/package.json`` which does
  not exist in that repository;
- an ``ImportError`` and an ``ENOENT`` on the runner's own scratch path.

None of those says the product is wrong, yet all three read as product
RED. Work was re-planned, and in one case reverted, on the strength of a
failure that belonged to the environment.

The axis
--------

This module answers one question about one observation: *whose failure
is this?*

- :data:`PRODUCT` — the check ran and the thing under test did not meet
  its criterion. A failing test, a lint error, an assertion, an exit
  code from a tool that really executed.
- :data:`ENVIRONMENT` — the workspace or toolchain could not support the
  check: a missing interpreter or binary, a module that is not
  installed, a file the command needed that is not in this checkout, a
  permission or disk failure.
- :data:`HARNESS` — the platform's own machinery broke or could not
  vouch for the result: no OS environment, a shell transport error, an
  unconfirmed cleanup, a policy route that did not answer.
- :data:`EXTERNAL` — something outside this machine failed: a route that
  timed out, a 5xx from a service, DNS, a third party's auth or rate
  limit.
- :data:`UNKNOWN` — no recognized signal. Deliberately the default.
  Guessing :data:`PRODUCT` for an unrecognized failure is precisely the
  mistake this module exists to stop, and it is the guess that costs the
  most: it blames the work.

Classification is by *signal*, not by intent. A racing browser smoke
whose driver raised is ``HARNESS``; the same smoke failing its assertion
cleanly is ``PRODUCT``, because from the outside that is all the
platform can honestly see. The class is recorded next to the evidence it
was derived from, so a human can disagree with it while reading the same
facts.

Note the deliberate separation from
:mod:`omnigent.runtime.failure_classification`, which answers a
different question — why a dispatched *turn* came back failed (agent
attempt, platform refusal, transient). Both axes can apply to one
incident and neither substitutes for the other.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: The check ran and the thing under test did not meet its criterion.
PRODUCT = "product"
#: The workspace or toolchain could not support the check.
ENVIRONMENT = "environment"
#: The platform's own machinery broke or could not vouch for the result.
HARNESS = "harness"
#: Something outside this machine failed.
EXTERNAL = "external"
#: No recognized signal; never assume the work is at fault.
UNKNOWN = "unknown"

FAILURE_CLASSES: tuple[str, ...] = (PRODUCT, ENVIRONMENT, HARNESS, EXTERNAL, UNKNOWN)

#: How much of each stream this module reads. The recorded detail keeps a
#: head and a tail of each stream; a signal further inside a 3 MB log is
#: not worth a scan on every check.
_SCAN_CHARS = 4000

# ── Signals ──────────────────────────────────────────────────────────
#
# Every pattern below was taken from a failure this platform actually
# recorded or from the error text of a tool it actually runs. They are
# matched case-insensitively against the observation's reason and the
# head/tail of stdout and stderr.

#: The platform could not produce a verdict at all. Checked first: when
#: the harness broke, nothing downstream of it can be trusted.
_HARNESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"no OS environment", re.I),
    re.compile(r"shell execution failed", re.I),
    re.compile(r"command cleanup is not confirmed", re.I),
    re.compile(r"command produced no exit code", re.I),
    re.compile(r"policy evaluation (?:unavailable|returned)", re.I),
    re.compile(r"relative path with no session workspace", re.I),
    re.compile(r"artifact unreadable", re.I),
    re.compile(r"runner (?:exited|disconnected|not bound)", re.I),
    re.compile(r"\bTraceback \(most recent call last\):[\s\S]*omnigent[\\/]", re.I),
)

#: The machine this ran on is not set up for the work.
_ENVIRONMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"command not found", re.I),
    re.compile(r"is not recognized as an internal or external command", re.I),
    re.compile(r"\bNo such file or directory\b", re.I),
    re.compile(r"\bENOENT\b"),
    re.compile(r"\bModuleNotFoundError\b"),
    re.compile(r"\bImportError\b"),
    re.compile(r"\bcannot find module\b", re.I),
    re.compile(r"\bpermission denied\b", re.I),
    re.compile(r"\bEACCES\b"),
    re.compile(r"\bno space left on device\b", re.I),
    re.compile(r"\bENOSPC\b"),
    re.compile(r"executable file not found", re.I),
    re.compile(r"could not (?:determine|find) (?:GOROOT|JAVA_HOME|the interpreter)", re.I),
    re.compile(r"\bvirtualenv\b.*\bnot\b", re.I),
)

#: Something off this machine failed.
_EXTERNAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:50[0-4])\b\s*(?:Bad Gateway|Service Unavailable|Gateway Time)", re.I),
    re.compile(r"\bconnection (?:refused|reset|timed out)\b", re.I),
    re.compile(r"\b(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|ENOTFOUND)\b"),
    re.compile(r"\bname or service not known\b", re.I),
    re.compile(r"\btemporary failure in name resolution\b", re.I),
    re.compile(r"\brate limit\b", re.I),
    re.compile(r"\bquota exceeded\b", re.I),
    re.compile(r"\b(?:401 Unauthorized|403 Forbidden)\b", re.I),
    re.compile(r"\bSSL(?:V3)?(?:_ERROR)?|certificate verify failed\b", re.I),
)

#: Fields of an observation detail whose text carries the signal.
_TEXT_FIELDS: tuple[str, ...] = (
    "reason",
    "stderr_head",
    "stderr_tail",
    "stdout_head",
    "stdout_tail",
)


@dataclass(frozen=True, slots=True)
class FailureVerdict:
    """One classification and the evidence it rests on.

    :param failure_class: One of :data:`FAILURE_CLASSES`.
    :param signal: The matched text, clipped — so a reader can check the
        verdict against the same evidence instead of trusting the label.
    :param field: Which detail field carried the signal, or ``None`` when
        the verdict came from the shape of the observation rather than
        from text.
    """

    failure_class: str
    signal: str | None = None
    field: str | None = None

    def as_detail(self) -> dict[str, Any]:
        """:returns: The record written alongside the check's own detail."""
        record: dict[str, Any] = {"class": self.failure_class}
        if self.signal is not None:
            record["signal"] = self.signal
        if self.field is not None:
            record["field"] = self.field
        return record


def _scan(detail: Mapping[str, Any]) -> tuple[str, str] | None:
    """Find the first recognized signal, harness first, then env, then external.

    :param detail: The observation detail.
    :returns: ``(class, "field: matched text")`` or ``None``.
    """
    texts = [
        (name, str(detail[name])[:_SCAN_CHARS])
        for name in _TEXT_FIELDS
        if isinstance(detail.get(name), str) and detail[name]
    ]
    for failure_class, patterns in (
        (HARNESS, _HARNESS_PATTERNS),
        (ENVIRONMENT, _ENVIRONMENT_PATTERNS),
        (EXTERNAL, _EXTERNAL_PATTERNS),
    ):
        for name, text in texts:
            for pattern in patterns:
                match = pattern.search(text)
                if match is not None:
                    return failure_class, f"{name}: {match.group(0)[:160]}"
    return None


def classify_failure(detail: Mapping[str, Any] | None) -> FailureVerdict:
    """Classify one failed acceptance observation.

    Order matters and is deliberate. A harness break invalidates
    everything below it, so it is recognized first; an environment gap
    explains an exit code that would otherwise read as product RED, so it
    outranks the exit code; an external signal outranks it too. Only a
    check that really executed and produced an exit code with no other
    recognized signal is called :data:`PRODUCT`.

    :param detail: The observation's ``detail`` mapping, or ``None``.
    :returns: The verdict. Never raises: unrecognized input is
        :data:`UNKNOWN`, which is a statement that the platform does not
        know, not a statement about the work.
    """
    if not isinstance(detail, Mapping):
        return FailureVerdict(UNKNOWN)
    if detail.get("cleanup_failed") is True:
        return FailureVerdict(HARNESS, "cleanup_failed", "cleanup_failed")
    scanned = _scan(detail)
    if scanned is not None:
        failure_class, signal = scanned
        return FailureVerdict(failure_class, signal, signal.split(":", 1)[0])
    if detail.get("timed_out") is True:
        # A timeout is the one shape that is genuinely ambiguous: the work
        # may be slow, the machine may be loaded, the route may be gone.
        return FailureVerdict(UNKNOWN, "timed_out", "timed_out")
    exit_code = detail.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return FailureVerdict(PRODUCT, f"exit_code: {exit_code}", "exit_code")
    if detail.get("exists") is False:
        # A declared artifact that was never produced is the work's own
        # failure: the criterion named the path before the work started.
        return FailureVerdict(PRODUCT, "artifact does not exist", "exists")
    if isinstance(detail.get("sha256"), str) and "expected_sha256" in detail:
        return FailureVerdict(PRODUCT, "sha256 mismatch", "sha256")
    return FailureVerdict(UNKNOWN)


__all__ = [
    "ENVIRONMENT",
    "EXTERNAL",
    "FAILURE_CLASSES",
    "HARNESS",
    "PRODUCT",
    "UNKNOWN",
    "FailureVerdict",
    "classify_failure",
]
