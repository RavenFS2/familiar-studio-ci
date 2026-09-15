Рантайм один — упакованный Windows-десктоп: бэкенд FamiliarStudioBackend.exe
на 127.0.0.1:16767. Провенанс проверять запросом, а не памятью:
GET /v1/info → build_commit равен вершине канона C:\FamiliarStudio-build.
WSL-рантайм (127.0.0.1:16777, клон /home/user/fs-server) отстранён решением
пользователя 2026-09-04 — не запускать, не обновлять, не предлагать.

Правка исходника не доезжает до запущенного приложения до пересборки: бэкенд
заморожен PyInstaller, порядок — docs/windows-desktop-dev.md. Пересборку и
подмену сборки выполняет человек.

Тесты на Windows гонять только точечно из неповышенной оболочки; ~8 красных
на чистом HEAD из-за POSIX-допущений — не регрессия, пока не сверен с чистым
деревом на том же коде.

codexWorkerReady:false почти всегда = разошлась версия codex CLI с пином
CodexProtocolContract, а не «ядро умерло».

Терминальные харнессы (*-native) на этом рантайме невозможны (нет tmux):
ростер fs-lead — claude-sdk / codex / antigravity / pi / grok (ACP) / copilot;
kiro (kiro-native) недоступен и вычёркивается префлайтом.

## Внешние возможности и GitHub Education

Текущая capability truth всегда выбирается из четырёх состояний:

- `entitled` — владелец или провайдер сообщил о доступе; не использовать.
- `configured` — зависимости и secret reference разрешились; ещё не
  использовать.
- `live_verified` — текущий минимальный вызов успешен, identity и timestamp
  наблюдены платформой; использовать только внутри policy scope.
- `unavailable` — dependency, auth, quota, host, policy или provider check не
  прошёл; не использовать.

2026-09-15 владелец сообщил об активации GitHub Education: состояние
`entitled`, а не `configured`. Owner report и source-конфигурация
не означает live_verified. Copilot worker требует текущих readiness и keychain-auth checks;
GitHub MCP требует Docker и операторскую переменную окружения
`GITHUB_PERSONAL_ACCESS_TOKEN`; её отсутствие не ломает загрузку bundle, а
оставляет capability в состоянии `unavailable`.
Codespaces, Actions allowance, Packages, Azure, Heroku, MongoDB, Sentry и другие
партнёрские офферы — ресурсы или entitlements, а не agent tools, пока нет
реального consumer и текущего live check. Значения токенов, ключей и паролей в
памяти не хранить. Этот файл — source seed для нового memory home; он не
обновляет существующую live memory и не доказывает packaged/live availability.
