import { useState } from "react";
import {
  ArrowUpRightIcon,
  CheckIcon,
  ChevronDownIcon,
  CircleDotIcon,
  FolderOpenIcon,
  PauseIcon,
  PlayIcon,
  XIcon,
} from "lucide-react";
import { useProjectGovernance } from "@/hooks/useProjectGovernance";
import { useJarvisCommand } from "@/hooks/useJarvisCommand";
import type { JarvisProfile } from "@/lib/jarvisApi";
import type { ProjectGovernance, ProjectMember } from "@/lib/projectGovernanceApi";
import { Link } from "@/lib/routing";
import type { JarvisSection } from "./JarvisNavigation";
import { eventSummary } from "./JarvisPanel";

const sectionCopy: Record<JarvisSection, { title: string; subtitle: string; index: string }> = {
  council: { title: "Совет", subtitle: "Независимые взгляды. Общее решение.", index: "01" },
  coordinators: {
    title: "Координаторы",
    subtitle: "От решения к работе по направлениям.",
    index: "02",
  },
  workers: { title: "Воркеры", subtitle: "Исполнители выбранного проекта.", index: "03" },
  projects: { title: "Проекты", subtitle: "Каждая идея — отдельная команда.", index: "04" },
  memory: { title: "Память", subtitle: "То, что остаётся с вами между задачами.", index: "05" },
  events: { title: "События", subtitle: "Изменения, которые требуют внимания.", index: "06" },
};
const roles: Record<string, { label: string; focus: string }> = {
  product: { label: "Продукт", focus: "Цель и ценность" },
  technical: { label: "Технологии", focus: "Подход и реализация" },
  delivery: { label: "Результат", focus: "Сроки и качество" },
};
const runtimeLabels: Record<string, string> = {
  working: "Работает",
  running: "Работает",
  idle: "Свободен",
  waiting: "Ожидает",
  launching: "Запускается",
  starting: "Запускается",
  failed: "Ошибка",
  completed: "Завершил работу",
};
const phases: Record<string, string> = {
  blind: "Независимые предложения",
  debate: "Обсуждение совета",
  ready: "План принят",
};
const eventLabels: Record<string, string> = {
  pending: "Ожидает обработки",
  dispatching: "Передаётся Джарвису",
  delivered: "Передано Джарвису",
  uncertain: "Доставка не подтверждена",
  exhausted: "Нужна проверка",
  acknowledged: "Просмотрено",
};

function MemberStatus({ member, state }: { member: ProjectMember; state: ProjectGovernance }) {
  const runtime = state.member_runtime?.[member.id];
  const status = runtime?.session_id === member.session_id ? runtime?.status : undefined;
  const label = !member.session_id
    ? "Не запускался"
    : status && Object.hasOwn(runtimeLabels, status)
      ? runtimeLabels[status]
      : "Статус неизвестен";
  return (
    <span className="jarvis-member-status" data-status={member.session_id ? status : "unbound"}>
      <i aria-hidden="true" />
      {label}
    </span>
  );
}

function TeamMember({ member, state }: { member: ProjectMember; state: ProjectGovernance }) {
  const supervisor = state.members.find((candidate) => candidate.id === member.supervisor_id);
  const workers = state.members.filter(
    (candidate) => candidate.role === "worker" && candidate.supervisor_id === member.id,
  );
  return (
    <article className="jarvis-member-card">
      <div className="jarvis-card-topline">
        <span className="jarvis-eyebrow">
          {member.role === "manager" ? "Координатор" : "Воркер"}
        </span>
        <MemberStatus member={member} state={state} />
      </div>
      <h3>{member.charter}</h3>
      <p className="jarvis-model-detail">{member.model || `Маршрут: ${member.route}`}</p>
      {member.provider_family && <span className="jarvis-family">{member.provider_family}</span>}
      {member.scope && <p className="jarvis-member-scope">{member.scope}</p>}
      <p className="jarvis-card-caption">
        {member.role === "worker"
          ? `Координатор: ${supervisor?.charter || "не указан"}`
          : `Воркеры в проекте: ${workers.length}`}
      </p>
      {member.session_id && (
        <Link
          className="jarvis-text-link"
          to={`/c/${encodeURIComponent(member.session_id)}`}
          aria-label={`Открыть чат ${member.charter}`}
        >
          Открыть чат <ArrowUpRightIcon aria-hidden="true" />
        </Link>
      )}
    </article>
  );
}

export function JarvisWorkspacePanel({
  section,
  profile,
  onClose,
  onNewProject,
}: {
  section: JarvisSection;
  profile: JarvisProfile;
  onClose: () => void;
  onNewProject?: () => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const teamSection = section === "council" || section === "coordinators" || section === "workers";
  const project =
    profile.projects.find((candidate) => candidate.session_id === selectedId) ??
    profile.projects[0];
  const councilId = project?.jarvis_session_id ? project.council_session_id : project?.session_id;
  const governance = useProjectGovernance(
    teamSection ? (councilId ?? null) : null,
    teamSection && Boolean(councilId),
  );
  const state = teamSection && councilId ? governance.data : null;
  const command = useJarvisCommand(profile);
  const copy = sectionCopy[section];
  const members =
    state?.members.filter(
      (member) => member.role === (section === "coordinators" ? "manager" : "worker"),
    ) ?? [];
  return (
    <aside className="jarvis-workspace-panel" aria-label={copy.title}>
      <header className="jarvis-panel-heading">
        <div>
          <span className="jarvis-eyebrow">
            {copy.index} <span aria-hidden="true">/</span> Контекст
          </span>
          <h2>{copy.title}</h2>
        </div>
        <button
          className="jarvis-icon-button"
          type="button"
          aria-label="Закрыть панель"
          onClick={onClose}
        >
          <XIcon aria-hidden="true" />
        </button>
      </header>
      <div className="jarvis-panel-content">
        <p className="jarvis-panel-intro">{copy.subtitle}</p>
        {section === "projects" && onNewProject && (
          <button
            type="button"
            className="jarvis-new-project jarvis-panel-new-project"
            onClick={onNewProject}
          >
            + Новый проект
          </button>
        )}
        {teamSection &&
          !councilId &&
          (profile.scope === "project" || project?.jarvis_session_id) && (
            <p className="jarvis-section-note">
              Команда подключится после обсуждения задачи с Джарвисом. Здесь появятся совет и ход
              разработки.
            </p>
          )}
        {teamSection && profile.projects.length > 0 && (
          <label className="jarvis-project-picker">
            <span className="jarvis-eyebrow">Проект</span>
            <span className="jarvis-select-wrap">
              <select
                value={project?.session_id ?? ""}
                onChange={(event) => setSelectedId(event.target.value)}
              >
                {profile.projects.map((item) => (
                  <option key={item.session_id} value={item.session_id}>
                    {item.title || "Проект без названия"}
                  </option>
                ))}
              </select>
              <ChevronDownIcon aria-hidden="true" />
            </span>
          </label>
        )}
        {teamSection && councilId && governance.isPending && (
          <p className="jarvis-empty" role="status">
            Загружаю команду проекта…
          </p>
        )}
        {teamSection && councilId && governance.error && (
          <div className="jarvis-notice" role="status">
            <p>Не удалось обновить команду.{state && " Показан последний полученный снимок."}</p>
            <button
              className="jarvis-text-button"
              type="button"
              onClick={() => void governance.refetch()}
            >
              Повторить
            </button>
          </div>
        )}
        {section === "council" && (
          <>
            {state?.passport.goal && (
              <div className="jarvis-passport">
                <span className="jarvis-eyebrow">Замысел проекта</span>
                <p>{state.passport.goal}</p>
                <span className="jarvis-phase">{phases[state.phase] ?? "Этап уточняется"}</span>
              </div>
            )}
            <div className="jarvis-card-stack">
              {profile.council.map((seat) => {
                const member = state?.members.find((candidate) => candidate.role === seat.role);
                const role = roles[seat.role];
                return (
                  <article key={seat.role} className="jarvis-council-card" data-seat={seat.role}>
                    <div className="jarvis-council-role">
                      <span className="jarvis-seat-mark" aria-hidden="true">
                        <CircleDotIcon />
                      </span>
                      <div>
                        <h3>{role?.label ?? seat.role}</h3>
                        <p>{role?.focus}</p>
                      </div>
                    </div>
                    <p className="jarvis-council-model">{seat.model}</p>
                    {member && state && (
                      <>
                        <MemberStatus member={member} state={state} />
                        {member.model && member.model !== seat.model && (
                          <p className="jarvis-card-caption">В проекте: {member.model}</p>
                        )}
                        <details className="jarvis-disclosure">
                          <summary>
                            {state.proposals[member.id]
                              ? "Предложение совета"
                              : "Предложение не опубликовано"}
                          </summary>
                          {state.proposals[member.id] && <p>{state.proposals[member.id]}</p>}
                          {state.discussion
                            .filter((item) => item.member_id === member.id)
                            .map((item) => (
                              <p key={item.id}>
                                {item.objection ? "Возражение: " : "Обсуждение: "}
                                {item.text}
                              </p>
                            ))}
                        </details>
                        {member.session_id && (
                          <Link
                            className="jarvis-text-link"
                            to={`/c/${encodeURIComponent(member.session_id)}`}
                          >
                            Диалог участника <ArrowUpRightIcon aria-hidden="true" />
                          </Link>
                        )}
                      </>
                    )}
                  </article>
                );
              })}
            </div>
            {state?.decision?.summary && (
              <details className="jarvis-decision" open>
                <summary>
                  <CheckIcon aria-hidden="true" />
                  Решение совета
                </summary>
                <p>{state.decision.summary}</p>
                {state.passport.acceptance && (
                  <p className="jarvis-card-caption">Готово, когда: {state.passport.acceptance}</p>
                )}
              </details>
            )}
            {!project && (
              <p className="jarvis-empty">
                Состав совета закреплён. Его работа появится здесь вместе с первым проектом.
              </p>
            )}
          </>
        )}
        {(section === "coordinators" || section === "workers") &&
          (members.length ? (
            <div className="jarvis-card-stack">
              {members.map((member) => (
                <TeamMember key={member.id} member={member} state={state!} />
              ))}
            </div>
          ) : (
            (!project || !governance.isPending) &&
            !governance.error && (
              <div className="jarvis-empty">
                <CircleDotIcon aria-hidden="true" />
                <p>
                  {section === "coordinators"
                    ? "Координаторы появятся после распределения направлений в протоколе проекта."
                    : "Воркеры появятся, когда команда назначит исполнителей."}
                </p>
              </div>
            )
          ))}
        {section === "projects" &&
          (profile.projects.length ? (
            <div className="jarvis-card-stack">
              {profile.projects.map((item) => (
                <Link
                  key={item.session_id}
                  className="jarvis-project-card"
                  to={`/c/${encodeURIComponent(item.jarvis_session_id || item.session_id)}`}
                >
                  <div className="jarvis-card-topline">
                    <FolderOpenIcon aria-hidden="true" />
                    <ArrowUpRightIcon aria-hidden="true" />
                  </div>
                  <h3>{item.title || "Проект без названия"}</h3>
                  <span className="jarvis-phase">
                    {item.phase === "discussion"
                      ? "Обсуждение с Джарвисом"
                      : item.phase
                        ? (phases[item.phase] ?? "Этап уточняется")
                        : "Этап пока не указан"}
                  </span>
                  <p className="jarvis-member-scope">{item.workspace}</p>
                </Link>
              ))}
            </div>
          ) : (
            <div className="jarvis-empty">
              <FolderOpenIcon aria-hidden="true" />
              <p>
                Расскажите Джарвису, какой проект вы хотите создать. Здесь появятся его команда и
                результат.
              </p>
            </div>
          ))}
        {section === "memory" && (
          <>
            <div className="jarvis-section-note">
              Предпочтения и выводы, которые Джарвис сохранил для следующих задач.
            </div>
            {profile.memory.length ? (
              <ol className="jarvis-memory-list">
                {profile.memory.map((item, index) => (
                  <li key={item.id}>
                    <span className="jarvis-memory-index" aria-hidden="true">
                      {String(index + 1).padStart(2, "0")}
                    </span>
                    <div>
                      <p>{item.text}</p>
                      <time dateTime={new Date(item.created_at * 1000).toISOString()}>
                        {new Date(item.created_at * 1000).toLocaleDateString()}
                      </time>
                    </div>
                  </li>
                ))}
              </ol>
            ) : (
              <p className="jarvis-empty">
                Сохранённых заметок пока нет. Важные предпочтения можно сообщить в диалоге.
              </p>
            )}
          </>
        )}
        {section === "events" && (
          <>
            <div className="jarvis-event-control">
              <span>{profile.paused ? "Наблюдение на паузе" : "Наблюдение включено"}</span>
              <button
                className="jarvis-icon-button"
                type="button"
                aria-label={profile.paused ? "Возобновить наблюдение" : "Приостановить наблюдение"}
                disabled={command.isPending || !profile.session_id}
                onClick={() => command.execute(profile.paused ? "resume" : "pause")}
              >
                {profile.paused ? (
                  <PlayIcon aria-hidden="true" />
                ) : (
                  <PauseIcon aria-hidden="true" />
                )}
              </button>
            </div>
            {command.error && (
              <p className="jarvis-notice" role="alert">
                {command.error.message}
              </p>
            )}
            {profile.events.length ? (
              <div className="jarvis-event-list">
                {profile.events.map((event) => (
                  <article
                    key={event.id}
                    className="jarvis-event-card"
                    data-event-status={event.status}
                  >
                    <span className="jarvis-eyebrow">
                      {eventLabels[event.status] ?? "Статус уточняется"}
                    </span>
                    <p>
                      {eventSummary(
                        event.summary,
                        profile.projects.find(
                          (item) => item.session_id === event.project_session_id,
                        )?.title,
                      )}
                    </p>
                    <time dateTime={new Date(event.created_at * 1000).toISOString()}>
                      {new Date(event.created_at * 1000).toLocaleString()}
                    </time>
                    {event.status !== "acknowledged" && (
                      <button
                        className="jarvis-text-button"
                        type="button"
                        disabled={command.isPending || !profile.session_id}
                        onClick={() => command.execute("acknowledge", { event_id: event.id })}
                      >
                        <CheckIcon aria-hidden="true" />
                        Отметить просмотренным
                      </button>
                    )}
                  </article>
                ))}
              </div>
            ) : (
              <p className="jarvis-empty">
                Новых событий пока нет. Здесь будут изменения проектов и замечания команды.
              </p>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
