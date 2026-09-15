# Provenance — fs-design-lab

Проверено: 2026-09-10. Lane `FS-DESIGN-AGENT-LOOP-20260910`.

This lab does not vendor foreign source trees into Familiar Studio.
It binds pinned upstreams through the platform's existing seams
(`skills/<name>/SKILL.md` + `tools/mcp/*.yaml`). The Figma PAT is not in
this tree; it lives in `%APPDATA%\Familiar Studio\backend\secrets\figma_pat`.

| Role | Upstream | Pin | License | What FS uses |
|---|---|---|---|---|
| Design protocol | [anthropics/skills](https://github.com/anthropics/skills) `skills/frontend-design` | git `41bbe19d1a1a7eaab5e7bb9050a417e5c6cffc8f` | Apache-2.0 | `load_skill frontend-design` |
| Visual verify | [microsoft/playwright-mcp](https://github.com/microsoft/playwright-mcp) npm `@playwright/mcp` | `0.0.80` (npm, Apache-2.0); git HEAD at bind `8a13ef8e9f7385a0f89477922127f31cbfde9761` | Apache-2.0 | HTTP MCP `http://127.0.0.1:18931/sse` |
| Figma read | [GLips/Figma-Context-MCP](https://github.com/GLips/Figma-Context-MCP) npm `figma-developer-mcp` | `0.13.2` | MIT | HTTP MCP `http://127.0.0.1:18932/sse` via `figma-mcp-launch.ps1` |
| UI verify skill | [anthropics/skills](https://github.com/anthropics/skills) `webapp-testing` | git `41bbe19d1a1a7eaab5e7bb9050a417e5c6cffc8f`; adapted to Playwright MCP (no python helper scripts) | Apache-2.0 | `load_skill webapp-testing` |
| Theme presets | [anthropics/skills](https://github.com/anthropics/skills) `theme-factory` + `themes/*.md` | git `41bbe19d1a1a7eaab5e7bb9050a417e5c6cffc8f`; 10 preset files vendored | Apache-2.0 | `load_skill theme-factory` |
| Static art | [anthropics/skills](https://github.com/anthropics/skills) `canvas-design` | git `41bbe19d1a1a7eaab5e7bb9050a417e5c6cffc8f`; condensed, no `canvas-fonts/` | Apache-2.0 | `load_skill canvas-design` |
| Design worker | product bundle `agents/fs_design/config.yaml` | `claude-sdk`; model resolved from the runtime/account default | — | parent roster `tools.agents: [fs_design]` |

`frontend-design/SKILL.md` keeps the upstream body and adds an FS wiring header.
`webapp-testing`, `theme-factory`, and `canvas-design` are modified derivatives
adapted to Familiar Studio's MCP/runtime seams. `LICENSE.upstream.txt` is the
upstream Apache-2.0 text.

Playwright is **not** copied into this repository. The MCP YAML points at a
loopback server the host process starts. Browsers live in
`D:\playwright-browsers` so C: is not filled.
