Живой сервер: omnigent server в WSL на 127.0.0.1:16777; клон /home/user/fs-server обновляется только через scripts/wsl-server.ps1 (-Stop, затем -Update).

Тесты на Windows гонять только из неповышенной оболочки; ~6-8 красных на чистом HEAD из-за POSIX-допущений — не регрессия, пока не сверено с чистым деревом.

codexWorkerReady:false почти всегда = разошлась версия codex CLI с пином CodexProtocolContract, а не «ядро умерло».

Native-харнессы не работают на Windows-хосте (нет tmux) — на WSL-хосте работают.
