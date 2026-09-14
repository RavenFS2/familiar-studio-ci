import type { JarvisProfile } from "@/lib/jarvisApi";
import { PlusIcon } from "lucide-react";
import "./jarvisWorkspace.css";

const statuses: Record<string, string> = {
  working: "В работе",
  running: "В работе",
  idle: "Ожидает задачу",
  waiting: "Ожидает",
  starting: "Подключается",
  launching: "Подключается",
  failed: "Требует внимания",
  completed: "Работа завершена",
  offline: "Не в сети",
};
export function JarvisIdentityHeader({
  profile,
  status,
  onNewProject,
}: {
  profile: JarvisProfile;
  status?: string;
  onNewProject?: () => void;
}) {
  const statusText =
    status && Object.hasOwn(statuses, status) ? statuses[status] : "Состояние уточняется";
  return (
    <header className="jarvis-identity" aria-label="Ваш Джарвис">
      <div className="jarvis-orbit" aria-hidden="true">
        <svg viewBox="0 0 80 80" fill="none">
          <circle className="jarvis-orbit-outer" cx="40" cy="40" r="32" />
          <ellipse
            className="jarvis-orbit-ring"
            cx="40"
            cy="40"
            rx="32"
            ry="13"
            transform="rotate(-38 40 40)"
          />
          <ellipse
            className="jarvis-orbit-ring jarvis-orbit-ring-cool"
            cx="40"
            cy="40"
            rx="30"
            ry="13"
            transform="rotate(38 40 40)"
          />
          <path className="jarvis-orbit-core" d="M40 24 51 40 40 56 29 40Z" />
          <circle className="jarvis-orbit-satellite" cx="65" cy="21" r="3" />
        </svg>
      </div>
      <div className="jarvis-identity-copy">
        <div className="jarvis-eyebrow">
          Familiar Studio <span aria-hidden="true">/</span>{" "}
          {profile.scope === "project" ? "Джарвис проекта" : "Личное пространство"}
        </div>
        <div className="jarvis-identity-title">
          <h1>Джарвис</h1>
          <span className="jarvis-model-chip">
            {profile.model === "claude-fable-5-1" ? "Fable 5.1" : profile.model}
          </span>
        </div>
        {profile.project_title ? (
          <div className="jarvis-project-title" title={profile.project_title}>
            {profile.project_title}
          </div>
        ) : (
          <p>Ваш замысел. Общая работа. Проверенный результат.</p>
        )}
      </div>
      <div className="jarvis-identity-state">
        {onNewProject && (
          <button type="button" className="jarvis-new-project" onClick={onNewProject}>
            <PlusIcon aria-hidden="true" />
            Новый проект
          </button>
        )}
        <span className="jarvis-presence" data-status={status ?? "unknown"}>
          <i aria-hidden="true" />
          {statusText}
        </span>
        <span className="jarvis-observation">
          {profile.paused ? "Наблюдение на паузе" : "Память и контекст сохраняются"}
        </span>
      </div>
    </header>
  );
}
