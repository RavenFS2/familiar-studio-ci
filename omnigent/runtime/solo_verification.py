"""Framework-owned mutation verification state for executor-backed solo turns."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

SOLO_VERIFICATION_COMMAND_ENV = "OMNIGENT_SOLO_VERIFICATION_COMMAND"
SOLO_VERIFICATION_MAX_REPAIRS = 3
_MUTATION_TOOLS = frozenset({"sys_os_edit", "sys_os_write"})
_EVIDENCE_TEXT_LIMIT = 12_000


def configured_verification_command() -> str | None:
    """Return the opt-in verification command, or ``None`` when disabled."""
    command = os.environ.get(SOLO_VERIFICATION_COMMAND_ENV, "").strip()
    return command or None


def solo_verification_framework_instructions() -> tuple[str, ...]:
    """Build the framework instruction for an enabled K7 verification gate."""
    command = configured_verification_command()
    if command is None:
        return ()
    return (
        "After any workspace mutation, completion is controlled by the framework. "
        f"The framework will run `{command}`; a passing result is valid only after "
        "the most recent mutation. If verification fails, repair the failure and "
        "let the framework verify again.",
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
    """One real verification command result tied to a mutation generation."""

    generation: int
    exit_code: int
    stdout: str
    stderr: str


@dataclass(slots=True)
class SoloVerificationState:
    """Per-turn K7 state machine for one executor-backed solo session."""

    command: str
    max_repair_rounds: int = SOLO_VERIFICATION_MAX_REPAIRS
    mutation_generation: int = 0
    verified_generation: int | None = None
    repair_rounds: int = 0
    last_evidence: VerificationEvidence | None = None

    @classmethod
    def from_environment(cls) -> SoloVerificationState | None:
        """Construct enabled state from the opt-in environment variable."""
        command = configured_verification_command()
        return cls(command=command) if command is not None else None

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
        """Record verification evidence for the current mutation generation."""
        self.last_evidence = VerificationEvidence(
            generation=self.mutation_generation,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )
        self.verified_generation = self.mutation_generation if exit_code == 0 else None

    def begin_repair(self) -> bool:
        """Consume one repair round, returning false when the ceiling is exhausted."""
        if self.repair_rounds >= self.max_repair_rounds:
            return False
        self.repair_rounds += 1
        return True

    def repair_message(self) -> dict[str, Any]:
        """Build a transient framework message containing the latest failure evidence."""
        evidence = self.last_evidence
        if evidence is None or evidence.exit_code == 0:
            raise RuntimeError("repair_message requires failed verification evidence")
        stdout = evidence.stdout[-_EVIDENCE_TEXT_LIMIT:]
        stderr = evidence.stderr[-_EVIDENCE_TEXT_LIMIT:]
        content = (
            f"Framework verification `{self.command}` failed with exit code "
            f"{evidence.exit_code} after mutation generation {evidence.generation}.\n\n"
            f"stdout:\n{stdout or '<empty>'}\n\nstderr:\n{stderr or '<empty>'}\n\n"
            "Diagnose this evidence, make a different repair mutation, and finish your "
            "response. The framework will run verification again after the repair."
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
