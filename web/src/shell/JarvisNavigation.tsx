import {
  ClipboardCheckIcon,
  ActivityIcon,
  BlocksIcon,
  BrainCircuitIcon,
  FolderOpenIcon,
  NetworkIcon,
  Settings2Icon,
  UsersRoundIcon,
  WrenchIcon,
} from "lucide-react";
import { Link } from "@/lib/routing";

export type JarvisSection =
  "council" | "coordinators" | "workers" | "projects" | "memory" | "events";
const sections = [
  { id: "council", label: "Совет", icon: UsersRoundIcon },
  { id: "coordinators", label: "Координаторы", icon: NetworkIcon },
  { id: "workers", label: "Воркеры", icon: BlocksIcon },
  { id: "projects", label: "Проекты", icon: FolderOpenIcon },
  { id: "memory", label: "Память", icon: BrainCircuitIcon },
  { id: "events", label: "События", icon: ActivityIcon },
] as const;
export function JarvisNavigation({
  section,
  onSelect,
  onOpenTools,
  onOpenSettings,
  onOpenHome,
}: {
  section: JarvisSection | null;
  onSelect: (section: JarvisSection | null) => void;
  onOpenTools: () => void;
  onOpenSettings: () => void;
  onOpenHome?: () => void;
}) {
  return (
    <nav className="jarvis-navigation" aria-label="Пространство Джарвиса">
      <button
        type="button"
        className="jarvis-nav-brand"
        aria-label="Главная Джарвиса"
        onClick={onOpenHome}
      >
        <span>FS</span>
        <i />
      </button>
      <div className="jarvis-nav-sections">
        {sections.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            type="button"
            className="jarvis-nav-button"
            aria-label={label}
            aria-pressed={section === id}
            onClick={() => onSelect(section === id ? null : id)}
          >
            <Icon aria-hidden="true" />
            <span>{label}</span>
          </button>
        ))}
      </div>
      <div className="jarvis-nav-utilities">
        <Link to="/results" className="jarvis-nav-button" aria-label="Результаты работы">
          <ClipboardCheckIcon aria-hidden="true" />
          <span>Результаты</span>
        </Link>
        <button
          type="button"
          className="jarvis-nav-button"
          aria-label="Инструменты"
          onClick={onOpenTools}
        >
          <WrenchIcon aria-hidden="true" />
          <span>Инструменты</span>
        </button>
        <button
          type="button"
          className="jarvis-nav-button"
          aria-label="Настройки"
          onClick={onOpenSettings}
        >
          <Settings2Icon aria-hidden="true" />
          <span>Настройки</span>
        </button>
      </div>
    </nav>
  );
}
