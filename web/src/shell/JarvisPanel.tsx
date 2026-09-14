import { OrbitIcon, PauseIcon, PlayIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Link } from "@/lib/routing";
import { useJarvisCommand } from "@/hooks/useJarvisCommand";
import type { JarvisProfile } from "@/lib/jarvisApi";

const roles: Record<string, string> = {
  product: "Продукт",
  technical: "Технологии",
  delivery: "Результат",
};
const phases: Record<string, string> = {
  blind: "Независимые предложения",
  debate: "Обсуждение совета",
  ready: "План принят",
};
const eventStatuses: Record<string, string> = {
  pending: "Ожидает обработки",
  dispatching: "Передаётся Джарвису",
  delivered: "Передано Джарвису",
  uncertain: "Доставка не подтверждена",
  exhausted: "Нужна проверка",
  acknowledged: "Просмотрено",
};

const taskStates: Record<string, string> = {
  succeeded: "завершено",
  failed: "с ошибкой",
  cancelled: "отменено",
  running: "в работе",
  pending: "ожидает",
  paused: "приостановлено",
};
const projectStatuses: Record<string, string> = {
  working: "Проект в работе",
  running: "Проект в работе",
  idle: "Проект ожидает продолжения",
  completed: "Проект завершён",
  failed: "В проекте произошёл сбой",
};

export function eventSummary(summary: string, projectTitle?: string): string {
  let parsed: unknown;
  try {
    parsed = JSON.parse(summary);
  } catch {
    // Coalesced events are newline-separated JSON snapshots, each possibly
    // truncated by the server. Never display their partial identifiers.
    const isSnapshot = (text: string) =>
      /^\s*\{\s*"(?:session_id|title|phase|tasks|errors|failed|status)"\s*:/.test(text);
    const lines = summary.split(/\r?\n/).filter((line) => line.trim());
    if (lines.length > 1 && lines.every(isSnapshot)) {
      return lines.map((line) => eventSummary(line, projectTitle)).join("\n\n");
    }
    return isSnapshot(summary)
      ? [projectTitle, "Подробности события недоступны."].filter(Boolean).join("\n")
      : summary;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return summary;
  const snapshot = parsed as Record<string, unknown>;
  const title =
    typeof snapshot.title === "string" && snapshot.title.trim() ? snapshot.title : projectTitle;
  const details: string[] = [];
  if (typeof snapshot.phase === "string" && phases[snapshot.phase])
    details.push(phases[snapshot.phase]);
  if (snapshot.failed === true) details.push("В проекте произошёл сбой");
  else if (typeof snapshot.status === "string" && projectStatuses[snapshot.status])
    details.push(projectStatuses[snapshot.status]);
  if (snapshot.time_budget_exceeded === true) details.push("Превышен срок проекта");
  if (Array.isArray(snapshot.tasks)) {
    const counts = new Map<string, number>();
    for (const task of snapshot.tasks) {
      const state = task && typeof task === "object" && "state" in task ? task.state : null;
      const label =
        typeof state === "string" ? (taskStates[state] ?? "статус не указан") : "статус не указан";
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
    const states = [...counts].map(([label, count]) => `${label}: ${count}`).join(", ");
    details.push(`Задачи в событии: ${snapshot.tasks.length}${states ? ` (${states})` : ""}`);
  }
  if (Array.isArray(snapshot.errors)) details.push(`Ошибок в событии: ${snapshot.errors.length}`);
  if (details.length === 0) details.push("Обновление проекта");
  return [title, ...details].filter(Boolean).join("\n");
}

export function JarvisPanel({
  profile,
  error,
  onRetry,
}: {
  profile: JarvisProfile;
  error?: Error | null;
  onRetry: () => void;
}) {
  const command = useJarvisCommand(profile);
  return (
    <section
      data-testid="jarvis-panel"
      aria-label="Джарвис — управление проектами"
      className="flex min-h-0 flex-1 flex-col overflow-hidden"
    >
      <header className="flex shrink-0 items-center gap-2 border-b border-border px-4 py-3">
        <OrbitIcon className="size-4 text-primary-on-surface" />
        <h2 className="text-sm font-medium">Джарвис</h2>
        <span className="ml-auto text-xs text-muted-foreground">
          {profile.paused ? "Наблюдение на паузе" : "Наблюдение включено"}
        </span>
      </header>
      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4 text-sm">
        {error && (
          <div role="status" className="space-y-2 text-xs text-destructive">
            <p>Не удалось обновить данные. Показан последний полученный снимок.</p>
            <Button size="sm" variant="outline" onClick={onRetry}>
              Повторить
            </Button>
          </div>
        )}
        {command.error && (
          <p role="alert" className="break-words text-xs text-destructive">
            {command.error.message}
          </p>
        )}
        <div className="space-y-2 rounded-xl border border-primary/20 bg-primary/5 p-3">
          <p className="font-medium">Постоянный управляющий</p>
          <p className="break-all text-xs text-muted-foreground">{profile.model}</p>
          {profile.workspace && (
            <p className="break-all text-[11px] text-muted-foreground">{profile.workspace}</p>
          )}
          <p className="text-xs text-muted-foreground">
            Ведёт проекты, хранит решения и получает события от команд.
          </p>
          <Button
            size="sm"
            variant="outline"
            disabled={command.isPending || !profile.session_id}
            onClick={() => command.execute(profile.paused ? "resume" : "pause")}
          >
            {profile.paused ? <PlayIcon className="size-3" /> : <PauseIcon className="size-3" />}
            {profile.paused ? "Возобновить" : "Приостановить"}
          </Button>
        </div>
        <section aria-label="Состав совета">
          <h3 className="mb-2 text-xs font-medium text-muted-foreground">Состав совета проектов</h3>
          <ul className="space-y-2">
            {profile.council.map((member) => (
              <li key={member.role} className="rounded-lg border border-border px-3 py-2">
                <p className="text-xs font-medium">{roles[member.role] ?? member.role}</p>
                <p className="mt-1 break-all text-xs text-muted-foreground">{member.model}</p>
              </li>
            ))}
          </ul>
        </section>
        <section aria-label="Проекты Джарвиса">
          <h3 className="mb-2 font-medium">
            Проекты <span className="text-muted-foreground">{profile.projects.length}</span>
          </h3>
          {profile.projects.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              Расскажите в чате, какой проект нужно создать или сопровождать.
            </p>
          ) : (
            <ul className="space-y-2">
              {profile.projects.map((project) => (
                <li key={project.session_id} className="rounded-lg border border-border p-3">
                  <Link
                    className="break-words font-medium text-primary-on-surface hover:underline"
                    to={`/c/${encodeURIComponent(project.jarvis_session_id || project.session_id)}`}
                  >
                    {project.title || "Проект"}
                  </Link>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {project.phase
                      ? (phases[project.phase] ?? project.phase)
                      : "Этап пока не указан"}
                  </p>
                  <p className="mt-1 break-all text-[11px] text-muted-foreground">
                    {project.workspace}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </section>
        <section aria-label="События проектов">
          <h3 className="mb-2 font-medium">События и замечания</h3>
          {profile.events.length === 0 ? (
            <p className="text-xs text-muted-foreground">Событий пока нет.</p>
          ) : (
            <ul className="space-y-2">
              {profile.events.map((event) => (
                <li key={event.id} className="space-y-2 rounded-lg border border-border p-3">
                  <p className="whitespace-pre-wrap break-words text-xs">
                    {eventSummary(
                      event.summary,
                      profile.projects.find(
                        (project) => project.session_id === event.project_session_id,
                      )?.title,
                    )}
                  </p>
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
                    <span>{eventStatuses[event.status] ?? event.status}</span>
                    <time dateTime={new Date(event.created_at * 1000).toISOString()}>
                      {new Date(event.created_at * 1000).toLocaleString()}
                    </time>
                  </div>
                  {event.status !== "acknowledged" && (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-auto px-0 py-1 text-xs"
                      disabled={command.isPending || !profile.session_id}
                      onClick={() => command.execute("acknowledge", { event_id: event.id })}
                    >
                      Отметить просмотренным
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
        <details className="text-xs">
          <summary className="cursor-pointer font-medium">Память · {profile.memory.length}</summary>
          <ul className="mt-2 space-y-2">
            {profile.memory.map((item) => (
              <li
                className="whitespace-pre-wrap break-words rounded-lg bg-muted/50 p-3"
                key={item.id}
              >
                {item.text}
              </li>
            ))}
          </ul>
        </details>
      </div>
    </section>
  );
}
