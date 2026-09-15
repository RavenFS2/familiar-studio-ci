"""Framework-owned mutation verification state for executor-backed solo turns.

A pass is exit code 0 — and, when ``OMNIGENT_SOLO_VERIFICATION_EXPECT`` is
set, the combined output must also match that pattern. "Exit 0" alone is
exactly how a gate passes while doing nothing (a shard that collected zero
tests, a wrapper ending in ``|| true``), so the marker requires positive
evidence of work, e.g. ``\\d+ passed``. Doctrine adapted from
HKUDS/CLI-Anything (Apache-2.0), HARNESS.md Phase 5: "Never trust that
export worked because it exited 0."
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

SOLO_VERIFICATION_COMMAND_ENV = "OMNIGENT_SOLO_VERIFICATION_COMMAND"
SOLO_VERIFICATION_EXPECT_ENV = "OMNIGENT_SOLO_VERIFICATION_EXPECT"
SOLO_VERIFICATION_MAX_REPAIRS = 2
_MUTATION_TOOLS = frozenset({"sys_os_edit", "sys_os_write"})
_EVIDENCE_TEXT_LIMIT = 12_000


def configured_verification_command() -> str | None:
    """Return the opt-in verification command, or ``None`` when disabled."""
    command = os.environ.get(SOLO_VERIFICATION_COMMAND_ENV, "").strip()
    return command or None


def configured_verification_expect() -> str | None:
    """Return the opt-in required-evidence pattern, or ``None`` when unset."""
    pattern = os.environ.get(SOLO_VERIFICATION_EXPECT_ENV, "").strip()
    return pattern or None


def _output_matches(pattern: str, output: str) -> bool:
    """Whether the required-evidence pattern matches the combined output.

    The pattern is a regex; one that does not compile degrades to literal
    substring matching rather than crashing session init or silently
    disabling the gate (both worse than a stricter match).

    :param pattern: The configured evidence pattern.
    :param output: Combined stdout+stderr of the verification run.
    :returns: ``True`` when the evidence marker is present.
    """
    try:
        return re.search(pattern, output) is not None
    except re.error:
        return pattern in output


def solo_verification_framework_instructions() -> tuple[str, ...]:
    """Build the framework instruction for an enabled K7 verification gate."""
    command = configured_verification_command()
    if command is None:
        return ()
    expect = configured_verification_expect()
    marker_clause = (
        f" A pass additionally requires the output to match `{expect}` — "
        "a clean exit that ran nothing does not count."
        if expect is not None
        else ""
    )
    return (
        "After any workspace mutation, completion is controlled by the framework. "
        f"The framework will run `{command}`; a passing result is valid only after "
        f"the most recent mutation.{marker_clause} If verification fails, repair "
        "the failure and let the framework verify again.",
    )


def is_mutation_tool(tool_name: str) -> bool:
    """Return whether a successfully dispatched tool advances mutation state."""
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3:
            tool_name = parts[2]
    return tool_name in _MUTATION_TOOLS


def tool_result_succeeded(result: dict[str, Any]) -> bool:
    """Return whether a structured tool result contains no failure marker."""
    if result.get("error"):
        return False
    return result.get("success") is not False


@dataclass(frozen=True, slots=True)
class VerificationEvidence:
    """One real verification command result tied to a mutation generation.

    :param marker_missing: The run exited 0 but its output lacked the
        required evidence pattern — a silent pass, recorded as a failure.
    """

    generation: int
    exit_code: int
    stdout: str
    stderr: str
    marker_missing: bool = False


@dataclass(slots=True)
class SoloVerificationState:
    """Per-turn K7 state machine for one executor-backed solo session."""

    command: str
    max_repair_rounds: int = SOLO_VERIFICATION_MAX_REPAIRS
    expect_pattern: str | None = None
    mutation_generation: int = 0
    verified_generation: int | None = None
    repair_rounds: int = 0
    last_evidence: VerificationEvidence | None = None

    @classmethod
    def from_environment(cls) -> SoloVerificationState | None:
        """Construct enabled state from the opt-in environment variables."""
        command = configured_verification_command()
        if command is None:
            return None
        return cls(command=command, expect_pattern=configured_verification_expect())

    @property
    def is_verified(self) -> bool:
        """Whether passing evidence belongs to the newest mutation."""
        return (
            self.mutation_generation > 0 and self.verified_generation == self.mutation_generation
        )

    @property
    def requires_verification(self) -> bool:
        """Whether mutated work lacks current passing evidence."""
        return self.mutation_generation > 0 and not self.is_verified

    def record_mutation(self) -> None:
        """Advance the mutation generation, invalidating older evidence."""
        self.mutation_generation += 1

    def record_verification(self, *, exit_code: int, stdout: str, stderr: str) -> None:
        """Record verification evidence for the current mutation generation.

        A pass is exit code 0 AND (when configured) the required-evidence
        pattern matching the combined output — a clean exit whose output
        shows no work is a failure, not a pass.
        """
        marker_missing = (
            exit_code == 0
            and self.expect_pattern is not None
            and not _output_matches(self.expect_pattern, f"{stdout}\n{stderr}")
        )
        self.last_evidence = VerificationEvidence(
            generation=self.mutation_generation,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            marker_missing=marker_missing,
        )
        passed = exit_code == 0 and not marker_missing
        self.verified_generation = self.mutation_generation if passed else None

    def begin_repair(self) -> bool:
        """Consume one repair round, returning false when the ceiling is exhausted."""
        if self.repair_rounds >= self.max_repair_rounds:
            return False
        self.repair_rounds += 1
        return True

    def repair_message(self) -> dict[str, Any]:
        """Build a transient framework message containing the latest failure evidence."""
        evidence = self.last_evidence
        if evidence is None or (evidence.exit_code == 0 and not evidence.marker_missing):
            raise RuntimeError("repair_message requires failed verification evidence")
        stdout = evidence.stdout[-_EVIDENCE_TEXT_LIMIT:]
        stderr = evidence.stderr[-_EVIDENCE_TEXT_LIMIT:]
        if evidence.marker_missing:
            failure_line = (
                f"Framework verification `{self.command}` returned exit code 0 after "
                f"mutation generation {evidence.generation}, but its output did not "
                f"match the required evidence pattern `{self.expect_pattern}` — the "
                "gate may have run nothing (zero tests collected, a swallowed "
                "failure, or the wrong target)."
            )
            advice = (
                "Make the verification actually exercise the mutated work, then "
                "finish your response. The framework will run verification again."
            )
        else:
            failure_line = (
                f"Framework verification `{self.command}` failed with exit code "
                f"{evidence.exit_code} after mutation generation {evidence.generation}."
            )
            advice = (
                "Diagnose this evidence, make a different repair mutation, and finish "
                "your response. The framework will run verification again after the repair."
            )
        content = (
            f"{failure_line}\n\n"
            f"stdout:\n{stdout or '<empty>'}\n\nstderr:\n{stderr or '<empty>'}\n\n"
            f"{advice}"
        )
        return {
            "role": "user",
            "content": content,
            "metadata": {"framework": True, "solo_verification_repair": True},
        }

    def record_tool_result(self, result: dict[str, Any]) -> None:
        """Parse and record a ``sys_os_shell`` verification result."""
        raw_exit_code = result.get("exit_code")
        if not isinstance(raw_exit_code, int):
            self.record_verification(
                exit_code=1,
                stdout=str(result.get("stdout") or ""),
                stderr=str(result.get("error") or "verification returned no integer exit_code"),
            )
            return
        self.record_verification(
            exit_code=raw_exit_code,
            stdout=str(result.get("stdout") or ""),
            stderr=str(result.get("stderr") or ""),
        )
