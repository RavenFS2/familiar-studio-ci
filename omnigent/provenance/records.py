"""One provenance record and the canonical digest both sides must agree on.

The recorder sees a tool result as the policy layer delivers it —
``event["data"]["result"]``, which is a ``str`` for locally dispatched
tools and may be a parsed object for an MCP result. The verifier sees the
same result as the conversation store kept it — the ``output`` string on
a ``function_call_output`` item. For the two to compare, the bytes fed to
the hash must be derived by a rule that is recorded alongside the digest,
not guessed later; that rule is :func:`canonical_text` and its choice is
stamped into the record as :class:`PayloadKind`.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Literal, cast

# Digest used for every record. Stamped into each record rather than
# assumed, so a future migration to another hash can be read off the data
# instead of inferred from the code that happens to be installed.
DIGEST_ALGORITHM = "sha256"

# Record schema version. Bumped when a field changes meaning; the
# verifier refuses versions it does not know rather than guessing.
RECORD_VERSION = 1

# How the payload was turned into bytes before hashing.
#
# ``text``   — the payload was already a ``str``; its UTF-8 bytes were hashed
#              verbatim. This is the case for every locally dispatched tool.
# ``json``   — the payload was a JSON-compatible object; it was serialized
#              with sorted keys and no whitespace before hashing.
# ``opaque`` — the payload was neither, so ``repr()`` was hashed. Recorded
#              honestly because such a digest is only reproducible by the
#              same Python version; the verifier treats it as unmatched
#              rather than pretending it can recompute it.
PayloadKind = Literal["text", "json", "opaque"]

_JSON_SEPARATORS = (",", ":")


def canonical_text(payload: object) -> tuple[str, PayloadKind]:
    """
    Reduce a tool-result payload to the exact text that gets hashed.

    :param payload: The result as the policy layer delivered it — a
        ``str`` for locally dispatched tools, a parsed object for some
        MCP results, e.g. ``{"documentId": "1New"}``.
    :returns: ``(text, kind)`` where *kind* records which rule produced
        *text*, e.g. ``("uid=0(root)", "text")``.
    """
    if isinstance(payload, str):
        return payload, "text"
    try:
        return (
            json.dumps(
                payload,
                sort_keys=True,
                separators=_JSON_SEPARATORS,
                ensure_ascii=False,
            ),
            "json",
        )
    except (TypeError, ValueError):
        # Not JSON-serializable. Hash something rather than dropping the
        # record — a record with an unreproducible digest still proves an
        # execution was observed, and ``opaque`` says so out loud.
        return repr(payload), "opaque"


def digest_payload(payload: object) -> tuple[str, PayloadKind, int]:
    """
    Compute the canonical digest of a tool-result payload.

    :param payload: The result as delivered to the policy layer.
    :returns: ``(hex_digest, kind, byte_length)`` where *byte_length* is
        the length of the canonical UTF-8 bytes, e.g.
        ``("9f86d0…", "text", 17)``.
    """
    text, kind = canonical_text(payload)
    raw = text.encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), kind, len(raw)


def digest_text(text: str) -> str:
    """
    Digest an already-canonical text exactly as :func:`digest_payload` would.

    Used by the verifier, which starts from the transcript's stored
    ``output`` string and may need to try more than one canonical form.

    :param text: The canonical text, e.g. ``'{"a":1}'``.
    :returns: Lowercase hex sha256 digest.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolResultRecord:
    """
    One observation: "the platform saw this output leave this tool."

    :param tool: Tool that produced the result, e.g. ``"sys_os_shell"``.
        ``None`` when the enforcement site could not resolve a name.
    :param call_id: The originating call id when the event carried one,
        e.g. ``"call_abc123"``. Frequently ``None``: on ``TOOL_RESULT``
        the policy event's ``request_data`` carries the tool-call payload
        (``name`` + ``arguments``), which need not include the id.
    :param digest: Canonical digest of the output, lowercase hex.
    :param payload_kind: Which rule produced the hashed text.
    :param output_bytes: Length of the canonical UTF-8 bytes. Cheap
        corroboration, and it makes a truncated transcript visible.
    :param observed_at: Unix epoch seconds at which the platform observed
        the result.
    :param harness: Harness that produced it when stamped, e.g.
        ``"codex-native"``. ``None`` for web / API sessions.
    :param model: Active model when known, e.g. ``"claude-opus-5"``.
    :param version: Record schema version.
    :param algorithm: Digest algorithm name.
    """

    tool: str | None
    call_id: str | None
    digest: str
    payload_kind: PayloadKind
    output_bytes: int
    observed_at: int
    harness: str | None = None
    model: str | None = None
    version: int = RECORD_VERSION
    algorithm: str = DIGEST_ALGORITHM

    @classmethod
    def observe(
        cls,
        *,
        payload: object,
        tool: str | None,
        call_id: str | None = None,
        harness: str | None = None,
        model: str | None = None,
        now: int | None = None,
    ) -> ToolResultRecord:
        """
        Build a record from a payload the platform just observed.

        :param payload: The tool result as delivered to the policy layer.
        :param tool: Resolved tool name, or ``None``.
        :param call_id: Originating call id when available.
        :param harness: Harness name when stamped.
        :param model: Active model when known.
        :param now: Override for the observation timestamp (tests).
        :returns: The record, not yet written anywhere.
        """
        digest, kind, size = digest_payload(payload)
        return cls(
            tool=tool,
            call_id=call_id,
            digest=digest,
            payload_kind=kind,
            output_bytes=size,
            observed_at=int(time.time()) if now is None else now,
            harness=harness,
            model=model,
        )

    def to_state_value(self) -> dict[str, Any]:  # type: ignore[explicit-any]
        """
        Render the record as the JSON-compatible dict stored in state.

        Keys are short because every record is persisted into a single
        compressed column; ``None`` values are omitted for the same
        reason.

        :returns: ``{"v", "algo", "d", "k", "n", "t", "at", ...}``.
        """
        value: dict[str, Any] = {  # type: ignore[explicit-any]
            "v": self.version,
            "algo": self.algorithm,
            "d": self.digest,
            "k": self.payload_kind,
            "n": self.output_bytes,
            "at": self.observed_at,
        }
        if self.tool is not None:
            value["t"] = self.tool
        if self.call_id is not None:
            value["c"] = self.call_id
        if self.harness is not None:
            value["h"] = self.harness
        if self.model is not None:
            value["m"] = self.model
        return value

    @classmethod
    def from_state_value(cls, value: object) -> ToolResultRecord | None:
        """
        Parse one stored record, or ``None`` when it is not one.

        Returns ``None`` rather than raising: the ledger lives in a
        shared key/value store, so an unparsable entry is a fact to
        report (it makes the ledger inconsistent), not a crash.

        :param value: A single entry read out of the records list.
        :returns: The parsed record, or ``None``.
        """
        if not isinstance(value, dict):
            return None
        digest = value.get("d")
        kind = value.get("k")
        if not isinstance(digest, str) or not digest:
            return None
        if kind not in ("text", "json", "opaque"):
            return None
        version = value.get("v")
        if not isinstance(version, int) or version != RECORD_VERSION:
            return None
        size = value.get("n")
        observed = value.get("at")
        return cls(
            tool=_optional_str(value.get("t")),
            call_id=_optional_str(value.get("c")),
            digest=digest,
            payload_kind=cast(PayloadKind, kind),
            output_bytes=size if isinstance(size, int) else -1,
            observed_at=observed if isinstance(observed, int) else 0,
            harness=_optional_str(value.get("h")),
            model=_optional_str(value.get("m")),
            version=version,
            algorithm=_optional_str(value.get("algo")) or DIGEST_ALGORITHM,
        )


def _optional_str(value: object) -> str | None:
    """
    Narrow *value* to ``str`` or ``None``.

    :param value: Any stored field value.
    :returns: The string, or ``None`` when it is not one.
    """
    return value if isinstance(value, str) else None
