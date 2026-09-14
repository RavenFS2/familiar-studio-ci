# Отдельный Джарвис для каждого проекта

Проверено: 2026-09-08. Лейн `FS-JARVIS-PROJECT-CHATS-20260908` в coordination `LANES.md`.

## Результат

На главном экране и в разделе проектов есть явная кнопка «Новый проект». Короткая форма задаёт название, хост и рабочую папку; нажатие «Начать обсуждение» создаёт отдельный постоянный чат Fable 5.1 без отправки сообщения и запуска совета. Пользователь обсуждает цель обычными сообщениями; готовая задача передаётся собственному совету этого проекта. Главный Jarvis и прежние проекты сохраняются.

Контекст проекта включает отдельную переписку, память, события и связь с советом. Сервер ограничивает project Jarvis своим проектом; модельный prompt не является границей полномочий. Открытие другого проекта переключает чат, а разделы совета/воркеров/памяти остаются привязаны к выбранному проекту. Общая главная страница показывает портфель. Реестр готов хранить несколько проектов, но эта работа не запускает их параллельно и не меняет глобальные ресурсные лимиты.

## DAG и владельцы

1. Backend producer `governance_state`: Jarvis store/router/runtime/observer/spec и focused Python tests. Результат — durable discussion identity, scoped profile/management, council handoff, routed observer events. Работа только в `jarvis-project-backend-20260908`; чужие component-activation shared paths не затрагиваются.
2. Dialog producer `governance_ui`: новый NewJarvisProjectDialog и тесты, отдельный worktree. Result — validated form, pending state, stable request ID across uncertain retry, no automatic model dispatch.
3. Root: web API/hooks, AppShell identity and scoped query, header/navigation/project entrypoints, integration tests. Depends on agreed backend contract and dialog component.
4. Independent reviewer: exact integrated SHA, authorization/context isolation and creation retry checks. Blocking findings return to owner.
5. Root integration: focused test/lint/type gates, fresh idle/build ownership, clean ff canon, ledger, backup and rebuild, native desktop acceptance, normal restart and invariant check.

## Контракт

- POST `/v1/jarvis/discussions`: request_id, title, host_id, workspace. Response session_id of project Jarvis and global jarvis profile.
- GET `/v1/jarvis?session_id=...`: project-scoped profile. Global GET remains backward compatible.
- Projects identify their own Jarvis chat and council session separately. Before council starts, no governance query targets a discussion as if it were an execution.
- Repeating the same request does not create another chat. Rebinding an existing request ID is rejected. Partial creation uses existing durable reservation/authority machinery, never silently regrants revoked access.

## Acceptance

- Visible New project button from home/chat and Projects panel; keyboard accessible; no submit with invalid host/path/title; pending and retry explain actual state.
- Two created projects have distinct chats and memory. Project A cannot read/send/track/acknowledge/pause project B through its Jarvis management context.
- Council begins only after a project conversation request, remains attached to that project, and event notifications go to its Jarvis rather than polluting global chat.
- Old global profile and legacy project links work. Existing drafts are preserved; changing scoped context does not show another project's cached memory/events.
- Focused Python/Vitest, static/type gates, exact-artifact independent review, native create/open/reopen without model dispatch, package/source/live identity and normal restart proof.
