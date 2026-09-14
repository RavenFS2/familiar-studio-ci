"""Non-executable OS environment for pre-admission tool schema inspection."""

from collections.abc import Sequence

from omnigent.inner.os_env import EditEntry, OpResult, OSEnvironment


class SchemaEnvironment(OSEnvironment):
    """Let the normal tool registry build schemas without starting a sandbox."""

    async def read(
        self,
        path: str,
        offset: int = 1,
        limit: int | None = None,
        max_binary_bytes: int | None = None,
        force_binary: bool = False,
    ) -> OpResult:
        raise RuntimeError("Schema inspection cannot execute OS operations")

    async def write(self, path: str, content: str) -> OpResult:
        raise RuntimeError("Schema inspection cannot execute OS operations")

    async def edit(
        self,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: Sequence[EditEntry] | None = None,
    ) -> OpResult:
        raise RuntimeError("Schema inspection cannot execute OS operations")

    async def shell(
        self, command: str, timeout: int | None = None, max_output: int | None = None
    ) -> OpResult:
        raise RuntimeError("Schema inspection cannot execute OS operations")
