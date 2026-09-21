import { ChevronDownIcon, GitBranchIcon, UsersIcon } from "lucide-react";
import type { ProjectGovernance, ProjectMember } from "@/lib/projectGovernanceApi";
import { cn } from "@/lib/utils";
import { Link } from "@/lib/routing";
import { AdaptiveDeliveryPanel, DeliveryProposalPanel } from "./AdaptiveDeliveryPanel";

interface Props {
  state: ProjectGovernance | null;
  error?: Error | null;
  onRetry?: () => void;
  className?: string;
  defaultExpanded?: boolean;
  docked?: boolean;
}

const roles = {
  product: "Продукт",
  technical: "Техника",
  delivery: "Поставка",
  manager: "Менеджер",
  worker: "Исполнитель",
};
const phases = {
  blind: "Независимые предложения",
  debate: "Обсуждение совета",
  ready: "Решение принято",
};
const statusLabels: Record<string, string> = {
  running: "Работает",
  launching: "Запускается",
  waiting: "Ожидает",
  idle: "Свободен",
  failed: "Ошибка",
  unknown: "Статус неизвестен",
};

function MemberCard({ member, state }: { member: ProjectMember; state: ProjectGovernance }) {
  const runtime = state.member_runtime?.[member.id];
  const status = runtime?.session_id === member.session_id ? runtime?.status : "unknown";
  const label = member.session_id
    ? (statusLabels[status ?? "unknown"] ?? statusLabels.unknown)
    : "Не запускался";
  const council = member.role !== "worker" && member.role !== "manager";
  const discussion = state.discussion.filter((item) => item.member_id === member.id);
  return (
    <article
      data-testid={`team-member-${member.id}`}
      className="min-w-0 rounded-lg border border-border bg-background p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <span className="text-xs font-medium text-muted-foreground">{roles[member.role]}</span>
        <span
          className={cn(
            "rounded-full bg-muted px-2 py-0.5 text-[11px]",
            status === "failed" && "text-destructive",
            status === "running" && "bg-accent text-accent-foreground",
          )}
        >
          {label}
        </span>
      </div>
      <p className="mt-2 line-clamp-2 break-words text-sm font-medium" title={member.charter}>
        {member.charter}
      </p>
      <p className="mt-1 break-words text-[11px] text-muted-foreground">
        Выбрано: {member.provider_family || "семейство неизвестно"} · {member.model || member.route}
      </p>
      {member.scope && (
        <p className="mt-1 break-all text-[11px] text-muted-foreground">Область: {member.scope}</p>
      )}
      {council && (
        <details className="mt-3 text-xs">
          <summary className="cursor-pointer text-muted-foreground">
            {state.proposals[member.id] ? "Предложение записано" : "Предложение пока не доступно"} ·{" "}
            {discussion.length ? "Обсуждение записано" : "Обсуждение впереди"}
          </summary>
          {state.proposals[member.id] && (
            <p className="mt-2 whitespace-pre-wrap break-words">{state.proposals[member.id]}</p>
          )}
          {discussion.map((item) => (
            <p key={item.id} className="mt-2 whitespace-pre-wrap break-words">
              {item.objection ? "Возражение: " : "Обсуждение: "}
              {item.text}
            </p>
          ))}
        </details>
      )}
      {member.memory.length > 0 && (
        <details className="mt-2 text-xs">
          <summary className="cursor-pointer text-muted-foreground">
            Память · {member.memory.length}
          </summary>
          <ul className="mt-2 list-disc space-y-1 pl-4">
            {member.memory.map((note, index) => (
              // Memory entries are append-only and can contain identical text.
              // oxlint-disable-next-line react/no-array-index-key
              <li key={index} className="whitespace-pre-wrap break-words">
                {note}
              </li>
            ))}
          </ul>
        </details>
      )}
      {member.session_id && (
        <Link
          to={`/c/${encodeURIComponent(member.session_id)}`}
          aria-label={`Открыть чат ${member.charter}`}
          className="mt-3 inline-block text-xs font-medium text-primary-on-surface underline-offset-4 hover:underline"
        >
          Открыть чат →
        </Link>
      )}
    </article>
  );
}

function Hierarchy({ parentId, state }: { parentId: string; state: ProjectGovernance }) {
  const children = state.members.filter((member) => member.supervisor_id === parentId);
  if (!children.length) return null;
  return (
    <ul
      data-testid={`team-children-${parentId}`}
      className="ml-2 mt-2 space-y-2 border-l border-border pl-3"
    >
      {children.map((member) => (
        <li key={member.id}>
          <MemberCard member={member} state={state} />
          {member.role === "manager" && <Hierarchy parentId={member.id} state={state} />}
        </li>
      ))}
    </ul>
  );
}

export function ProjectTeamPanel({
  state,
  error,
  onRetry,
  className,
  defaultExpanded = false,
  docked = false,
}: Props) {
  if (!state && !error) return null;
  const council =
    state?.members.filter((member) => member.role !== "manager" && member.role !== "worker") ?? [];
  const active = Object.values(state?.member_runtime ?? {}).filter(
    (member) => member.status === "running" || member.status === "launching",
  ).length;
  const remainingMinutes =
    state?.timing?.deadline_at != null && state.server_time != null
      ? Math.max(0, Math.ceil((state.timing.deadline_at - state.server_time) / 60))
      : null;
  const Container = docked ? "section" : "details";
  const Heading = docked ? "div" : "summary";
  return (
    <div
      className={cn(docked ? "flex min-h-0 flex-1 flex-col" : "shrink-0 px-3 md:px-4", className)}
    >
      <Container
        open={docked ? undefined : defaultExpanded || undefined}
        className={
          docked
            ? "flex min-h-0 flex-1 flex-col overflow-hidden"
            : "group/team mx-auto mb-1 max-w-3xl overflow-hidden rounded-xl border border-border bg-card shadow-sm"
        }
        data-testid="project-team-panel"
      >
        <Heading
          className={cn(
            "flex shrink-0 list-none items-center gap-2 px-3 py-2.5 text-sm [&::-webkit-details-marker]:hidden",
            !docked && "cursor-pointer",
          )}
        >
          <UsersIcon className="size-4 shrink-0 text-primary-on-surface" aria-hidden="true" />
          <span className="font-medium">Команда проекта</span>
          {state && (
            <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
              {state.members.length} участников{state.member_runtime && ` · ${active} работают`} ·{" "}
              {phases[state.phase]}
            </span>
          )}
          {!docked && (
            <ChevronDownIcon
              className="ml-auto size-4 shrink-0 text-muted-foreground transition-transform group-open/team:rotate-180"
              aria-hidden="true"
            />
          )}
        </Heading>
        <div
          className={cn(
            "space-y-4 overflow-y-auto border-t border-border p-3 sm:p-4",
            docked ? "min-h-0 flex-1" : "max-h-[min(60vh,580px)]",
          )}
        >
          {error && (
            <div
              role="status"
              className="flex flex-wrap items-center justify-between gap-2 text-xs text-destructive"
            >
              <span>
                Не удалось обновить команду.{state && " Показан последний полученный снимок."}
              </span>
              <button
                type="button"
                onClick={onRetry}
                className="rounded-md border border-border px-2 py-1 text-foreground"
              >
                Повторить
              </button>
            </div>
          )}
          {state && (
            <>
              {state.delivery_proposal && (
                <DeliveryProposalPanel
                  proposal={state.delivery_proposal}
                  sessionId={state.root_session_id}
                  revision={state.revision}
                  onRefresh={onRetry}
                />
              )}
              {state.work_queue?.version === 2 && (
                <AdaptiveDeliveryPanel
                  graph={state.work_queue}
                  sessionId={state.root_session_id}
                  revision={state.revision}
                  onRefresh={onRetry}
                />
              )}
              <section aria-label="Протокол проекта" className="rounded-lg bg-muted/50 p-3">
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="font-medium">Паспорт принят</span>
                  <span aria-hidden="true">→</span>
                  <span className="rounded-full bg-accent px-2 py-1 text-accent-foreground">
                    {phases[state.phase] ?? state.phase}
                  </span>
                </div>
                <h3 className="mt-3 break-words text-sm font-semibold">{state.passport.goal}</h3>
                <p className="mt-1 whitespace-pre-wrap break-words text-xs text-muted-foreground">
                  {state.passport.outcome}
                </p>
                <details className="mt-3 text-xs">
                  <summary className="cursor-pointer font-medium">Приёмка и подготовка</summary>
                  <dl className="mt-2 space-y-2">
                    {Object.entries({
                      acceptance: "Готово, когда",
                      scope_in: "В проекте",
                      scope_out: "За рамками",
                      tools: "Инструменты",
                      environment: "Окружение",
                      first_milestone: "Первый результат",
                    }).map(
                      ([key, label]) =>
                        state.passport[key] && (
                          <div key={key}>
                            <dt className="text-muted-foreground">{label}</dt>
                            <dd className="whitespace-pre-wrap break-words">
                              {state.passport[key]}
                            </dd>
                          </div>
                        ),
                    )}
                  </dl>
                </details>
                <p className="mt-3 text-[11px] text-muted-foreground">
                  До {state.limits.max_active} одновременно ·{" "}
                  {Object.keys(state.reservations).length}/{state.limits.max_dispatches} назначений
                  · до {state.limits.max_per_account} на аккаунт
                </p>
                {remainingMinutes != null && (
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    Осталось по серверу: {remainingMinutes} мин на момент снимка
                  </p>
                )}
                <p className="mt-2 text-[11px] text-muted-foreground">
                  Подготовка и изменения остаются в чате. Здесь — состояние и решения команды.
                </p>
              </section>
              <section aria-label="Совет координаторов">
                <h3 className="mb-2 flex items-center gap-2 text-xs font-semibold">
                  <UsersIcon className="size-3.5" aria-hidden="true" />
                  Совет координаторов
                </h3>
                <div className={cn("grid gap-2", !docked && "sm:grid-cols-3")}>
                  {council.map((member) => (
                    <MemberCard key={member.id} member={member} state={state} />
                  ))}
                </div>
              </section>
              {state.decision && (
                <details className="rounded-lg border border-border p-3 text-xs">
                  <summary className="cursor-pointer font-medium">Решение совета</summary>
                  <p className="mt-2 whitespace-pre-wrap break-words">{state.decision.summary}</p>
                  {Object.entries(state.decision.resolutions).map(([id, resolution]) => (
                    <p key={id} className="mt-2 whitespace-pre-wrap break-words">
                      {resolution}
                    </p>
                  ))}
                </details>
              )}
              {state.members.some((member) => member.supervisor_id) && (
                <section aria-label="Иерархия разработки">
                  <h3 className="mb-2 flex items-center gap-2 text-xs font-semibold">
                    <GitBranchIcon className="size-3.5" aria-hidden="true" />
                    Иерархия разработки
                  </h3>
                  {council
                    .filter((member) =>
                      state.members.some((child) => child.supervisor_id === member.id),
                    )
                    .map((member) => (
                      <div key={member.id} className="mt-3">
                        <p className="text-xs font-medium text-muted-foreground">
                          {roles[member.role]} →
                        </p>
                        <Hierarchy parentId={member.id} state={state} />
                      </div>
                    ))}
                </section>
              )}
              <p className="text-[10px] text-muted-foreground">
                Выбранные модели — конфигурация маршрутов. Статус сессии не означает приёмку
                результата.
                {state.server_time &&
                  ` Снимок сервера: ${new Date(state.server_time * 1000).toLocaleTimeString("ru-RU")}.`}
              </p>
            </>
          )}
        </div>
      </Container>
    </div>
  );
}
