# fs-design-lab — дизайн-цикл агентов ФС

Проверено: 2026-09-10 (лейн `FS-DESIGN-AGENT-LOOP-20260910`).

## Зачем

Агенты ФС умеют писать HTML, но без протокола дают шаблонный UI, и без
браузера не проверяют результат. Этот бандл подключает два GitHub-апстрима
через **штатные швы** платформы, а не кладёт репозитории рядом:

1. `load_skill frontend-design` — протокол отличимого визуального плана.
2. `load_skill fs-ui-redesign` — какие файлы ФС трогать при редизайне шелла.
3. `load_skill figma-handoff` — разбор `figma.com/design/<KEY>` → MCP.
4. `load_skill webapp-testing` — проверка через Playwright MCP, не python-скрипты.
5. `load_skill theme-factory` — 10 пресетов в `themes/`.
6. `load_skill canvas-design` — постер/арт через HTML + screenshot.
7. MCP `playwright` `:18931` и `figma` `:18932`.
8. Встроенный воркер **`fs_design`** — координатор бандла передаёт ему дизайн.

## Потребитель / триггер / эффект

| | |
|---|---|
| Потребитель | координатор `fs-design-lab` |
| Триггер | запрос собрать или перестилить UI |
| Эффект | `sys_session_send` запускает `fs_design`; воркер загружает skill и проверяет результат через MCP |

Все шесть skills и оба MCP-конфига находятся внутри
`agents/fs_design/`. Удаление worker-конфига или связи `tools.agents` ломает
consumer-path тест. Живой десктоп и WHOCPA сам бандл не перезапускает.

## Поднять Playwright (один раз на машине)

Браузеры на `D:\playwright-browsers` — на C: мало места.

```
$env:PLAYWRIGHT_BROWSERS_PATH='D:\playwright-browsers'
npx -y @playwright/mcp@0.0.80 --headless --isolated --host 127.0.0.1 --port 18931 --allowed-hosts "*"
```

Без этого сервера агент честно пишет `PLAYWRIGHT_MCP_UNAVAILABLE`.

## Поднять Figma MCP

PAT лежит в `%APPDATA%\Familiar Studio\backend\secrets\figma_pat` (не в git).

```
powershell -NoProfile -File ".\agents\fs_design\tools\figma-mcp-launch.ps1"
```

Без сервера — `FIGMA_MCP_UNAVAILABLE`. Для чтения макета нужна ссылка
`figma.com/design/<FILE_KEY>/...`; PAT не умеет выдать полный список файлов
без ключа.

Снимок текущего UI: `CURRENT-UI.md`. Пакет под будущий редизайн: `REDESIGN-BRIEF.md`.

## Проверки без LLM

Из product worktree:

```
python -m pytest tests/e2e/omnigent/test_fs_design_lab_example.py -q
```

Живой `load_skill` на бандле omni — см. evidence лейна.

## Как дать ссылку Figma платформе (не этому чату)

1. Убедись, что Figma MCP поднят (`figma-mcp-launch.ps1`) и Playwright на `:18931`.
2. Открой в Familiar Studio новый чат с агентом **fs-design-lab**.
3. Вставь ссылку целиком, например:

```
Сделай по этому макету. Координатор должен диспетчить fs_design.
https://www.figma.com/design/XXXXXXXX/Name?node-id=12-34
Это редизайн шелла Familiar Studio. Диспетчи fs_design.
```

Координатор должен отдать работу воркеру `fs_design`. Не вставляй PAT — он уже на хосте.
