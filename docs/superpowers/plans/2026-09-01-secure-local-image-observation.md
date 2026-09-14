# Secure local image observation implementation plan

**Goal:** Give worker agents a workspace-scoped `sys_os_view_image` tool whose
pixels reach vision-capable models as structured image content without
weakening browser URL policy.

**Source boundary:** This is a source candidate only. It does not install,
restart, merge, push, release, or exercise the live Familiar Studio runtime.

## Contract

- Reuse `OSEnvironment.read` for path authorization and its optional
  forced-binary mode for byte-bounded payload delivery. Relative traversal
  and symlink escapes stay blocked; absolute reads need an existing sandbox
  grant.
- Accept only PNG, JPEG, GIF, or WebP whose decoded magic bytes match the
  declared media type.
- Read at most 5,000,001 raw bytes and reject anything over the 5,000,000-byte
  model-input ceiling without returning a partial base64 payload.
- Return the canonical MCP image shape:
  `{"type":"image","data":"<base64>","mimeType":"image/png"}`.
- Convert that shape at each real provider boundary: Claude MCP/SDK, Codex
  dynamic-tool `inputImage`, OpenAI Agents structured image output, ACP MCP,
  and both Pi bridges.
- Never treat arbitrary malformed JSON or mismatched magic bytes as an image.
- Never record image-shaped `data` in provider logs, even when MIME/signature
  validation fails; malformed payloads may remain model-visible diagnostic
  text where the existing provider contract requires it.
- Keep browser `file://`, loopback, and private-network denial unchanged.

## DAG

1. **Validation leaf** — add a stdlib-only parser/builder for the canonical
   image result. Verify valid signatures, canonical base64, MIME mismatch,
   malformed payloads, and data-URL conversion.
2. **Workspace tool** — add `sys_os_view_image` beside the existing
   `sys_os_read` tool and route it through the same `OSEnvironment`. Verify
   valid workspace read, text/corrupt rejection, size rejection, traversal,
   and symlink escape denial.
3. **Dispatch/admission** — advertise and execute the tool through the native
   relay, and include it in the standard OS-tool approval policy.
4. **Provider delivery** — adapt the canonical result to each provider's
   structured image format. Tests must assert the provider-facing content is
   an image block and that the base64 is not placed in a text block.
5. **Verification/review** — run focused pytest, Ruff, Pyrefly, diff-check,
   then obtain an independent read-only correctness/security review. Any
   blocker returns as a bounded fix and repeats the focused gates.

## Acceptance evidence

- Honest RED from tests written before the implementation.
- Focused GREEN across validation, tool, runner, provider, Pi, and policy
  cases.
- Exact source diff and independent `APPROVE` with zero blockers.
- Explicitly report that installed/runtime behavior is still unproven until
  the user transfers install/`LIVE-RUN` ownership.
