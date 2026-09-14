import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { JarvisNavigation } from "./JarvisNavigation";
import { JarvisIdentityHeader } from "./JarvisIdentityHeader";
import { JarvisWorkspacePanel } from "./JarvisWorkspacePanel";
import { jarvisFixture } from "./JarvisPanel.fixture";
import { projectTeamFixture } from "./ProjectTeamPanel.fixture";
import type { ProjectGovernance } from "@/lib/projectGovernanceApi";
import type { JarvisSection } from "./JarvisNavigation";
import { JARVIS_QUERY_KEY } from "@/hooks/useJarvis";
import { projectJarvisQueryKey } from "@/hooks/useProjectJarvis";

const governance = vi.hoisted(() => ({
  data: null as ProjectGovernance | null,
  isPending: false,
  error: null as Error | null,
  refetch: vi.fn(),
}));
const useGovernance = vi.hoisted(() => vi.fn());
const manage = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/useProjectGovernance", () => ({
  useProjectGovernance: (...args: unknown[]) => {
    useGovernance(...args);
    return governance;
  },
}));
vi.mock("@/lib/jarvisApi", () => ({ manageJarvis: manage }));
beforeEach(() => {
  vi.clearAllMocks();
  governance.data = projectTeamFixture;
  governance.isPending = false;
  governance.error = null;
});
afterEach(cleanup);
it("offers New project in the primary header and names the active project", () => {
  const onNewProject = vi.fn();
  render(
    <JarvisIdentityHeader
      profile={{ ...jarvisFixture, scope: "project", project_title: "Атлас" }}
      onNewProject={onNewProject}
    />,
  );
  expect(screen.getByText("Атлас")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Новый проект" }));
  expect(onNewProject).toHaveBeenCalledOnce();
});
it("keeps a delayed project command in its own cache after switching to the global portfolio", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(JARVIS_QUERY_KEY, jarvisFixture);
  const ownProfile = {
    ...jarvisFixture,
    scope: "project" as const,
    session_id: "jarvis-project-a",
    projects: [],
    memory: [],
    events: [],
  };
  let finish!: (value: unknown) => void;
  manage.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const tree = (profile = ownProfile as typeof jarvisFixture) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <JarvisWorkspacePanel
          section={profile.scope === "project" ? "events" : "projects"}
          profile={profile}
          onClose={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree());
  fireEvent.click(screen.getByRole("button", { name: "Приостановить наблюдение" }));
  await waitFor(() => expect(manage).toHaveBeenCalled());
  view.rerender(tree(jarvisFixture));
  finish({ ...ownProfile, paused: true });
  await waitFor(() =>
    expect(client.getQueryData(projectJarvisQueryKey("jarvis-project-a"))).toMatchObject({
      paused: true,
      session_id: "jarvis-project-a",
    }),
  );
  expect(client.getQueryData(JARVIS_QUERY_KEY)).toEqual(jarvisFixture);
});
it("opens project Jarvis rather than its council execution", () => {
  mount("projects", {
    ...jarvisFixture,
    projects: [
      {
        ...jarvisFixture.projects[0],
        jarvis_session_id: "project-jarvis",
        council_session_id: "project-council",
      },
    ],
  });
  expect(screen.getByRole("link", { name: /Jarvis|Focus|проверка/i })).toHaveAttribute(
    "href",
    "/fs/c/project-jarvis",
  );
});
it("does not query governance before the discussion starts its council", () => {
  mount("workers", {
    ...jarvisFixture,
    projects: [
      {
        ...jarvisFixture.projects[0],
        jarvis_session_id: "project-jarvis",
        council_session_id: null,
        phase: "discussion",
      },
    ],
  });
  expect(useGovernance).toHaveBeenCalledWith(null, false);
  expect(screen.getByText(/после обсуждения/i)).toBeInTheDocument();
});
function mount(section: JarvisSection, profile = jarvisFixture, onClose = vi.fn()) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter basename="/fs" initialEntries={["/fs/"]}>
        <JarvisWorkspacePanel section={section} profile={profile} onClose={onClose} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
it("opens each section, toggles the selected one, and keeps tools/settings reachable", () => {
  const onSelect = vi.fn(),
    tools = vi.fn(),
    settings = vi.fn();
  render(
    <MemoryRouter>
      <JarvisNavigation
        section="council"
        onSelect={onSelect}
        onOpenTools={tools}
        onOpenSettings={settings}
      />
    </MemoryRouter>,
  );
  expect(screen.getByRole("link", { name: "Результаты работы" })).toHaveAttribute(
    "href",
    "/results",
  );
  fireEvent.click(screen.getByRole("button", { name: "Совет" }));
  expect(onSelect).toHaveBeenLastCalledWith(null);
  for (const [label, section] of [
    ["Координаторы", "coordinators"],
    ["Воркеры", "workers"],
    ["Проекты", "projects"],
    ["Память", "memory"],
    ["События", "events"],
  ]) {
    fireEvent.click(screen.getByRole("button", { name: label }));
    expect(onSelect).toHaveBeenLastCalledWith(section);
  }
  fireEvent.click(screen.getByRole("button", { name: "Инструменты" }));
  expect(tools).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Настройки" }));
  expect(settings).toHaveBeenCalledOnce();
});
it("presents the permanent identity without inventing live readiness", () => {
  render(<JarvisIdentityHeader profile={jarvisFixture} />);
  expect(screen.getByRole("heading", { name: "Джарвис" })).toBeInTheDocument();
  expect(screen.getByText("Fable 5.1")).toBeInTheDocument();
  expect(screen.getByText("Состояние уточняется")).toBeInTheDocument();
});
it("shows only actual workers, their manager, and matching runtime state", () => {
  mount("workers");
  expect(screen.getByText("UI")).toBeInTheDocument();
  expect(screen.getByText("Ошибка")).toBeInTheDocument();
  expect(screen.getByText("Не запускался")).toBeInTheDocument();
  expect(screen.getAllByText(/Координатор: Разработка/)).toHaveLength(2);
  expect(screen.queryByText("Цель и польза")).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Открыть чат UI" })).toHaveAttribute(
    "href",
    "/fs/c/ui-session",
  );
});
it("uses the chosen project, hides blind opinions, and shows the pinned council", () => {
  governance.data = { ...projectTeamFixture, proposals: {}, discussion: [] };
  const profile = {
    ...jarvisFixture,
    projects: [
      ...jarvisFixture.projects,
      { ...jarvisFixture.projects[0], session_id: "second", title: "Второй проект" },
    ],
  };
  mount("council", profile);
  for (const member of jarvisFixture.council)
    expect(screen.getByText(member.model)).toBeInTheDocument();
  expect(screen.queryByText(projectTeamFixture.proposals.product)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Проект"), { target: { value: "second" } });
  expect(useGovernance).toHaveBeenLastCalledWith("second", true);
});
it("does not poll teams for memory or invent a roster when no project exists", () => {
  const { unmount } = mount("memory");
  expect(useGovernance).toHaveBeenLastCalledWith(null, false);
  expect(screen.getByText(jarvisFixture.memory[0].text)).toBeInTheDocument();
  unmount();
  governance.data = null;
  mount("coordinators", { ...jarvisFixture, projects: [] });
  expect(screen.getByText(/Координаторы появятся/)).toBeInTheDocument();
  expect(screen.queryByText("Разработка")).not.toBeInTheDocument();
});
it("offers retry for team errors and clearly marks stale data", () => {
  governance.error = new Error("offline");
  mount("coordinators");
  expect(screen.getByRole("status")).toHaveTextContent("последний полученный снимок");
  fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
  expect(governance.refetch).toHaveBeenCalledOnce();
});
it("renders readable deadline events and acknowledges the exact event", async () => {
  manage.mockResolvedValue(jarvisFixture);
  const close = vi.fn();
  mount(
    "events",
    {
      ...jarvisFixture,
      events: [
        { ...jarvisFixture.events[0], summary: '{"phase":"ready","time_budget_exceeded":true}' },
      ],
    },
    close,
  );
  expect(screen.getByText(/Превышен срок проекта/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Отметить просмотренным" }));
  await waitFor(() =>
    expect(manage).toHaveBeenCalledWith("jarvis-session", "acknowledge", { event_id: "event-1" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Закрыть панель" }));
  expect(close).toHaveBeenCalledOnce();
});

it("does not label a rebound worker with the previous session's runtime", () => {
  governance.data = {
    ...projectTeamFixture,
    member_runtime: { ui: { session_id: "previous-session", status: "running" } },
  };
  mount("workers");
  expect(screen.getByText("Статус неизвестен")).toBeInTheDocument();
  expect(screen.queryByText("Работает")).not.toBeInTheDocument();
});

it("distinguishes loading a roster from an empty team", () => {
  governance.data = null;
  governance.isPending = true;
  mount("coordinators");
  expect(screen.getByRole("status")).toHaveTextContent("Загружаю команду проекта");
  expect(screen.queryByText(/Координаторы появятся/)).not.toBeInTheDocument();
});

it("opens existing project chats without polling a project team", () => {
  mount("projects");
  expect(screen.getByRole("link", { name: /Focus Sprint/ })).toHaveAttribute(
    "href",
    "/fs/c/focus-project",
  );
  expect(useGovernance).toHaveBeenLastCalledWith(null, false);
});

it("keeps observation unchanged when pausing fails", async () => {
  manage.mockRejectedValue(new Error("Не удалось приостановить"));
  mount("events");
  fireEvent.click(screen.getByRole("button", { name: "Приостановить наблюдение" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось приостановить");
  expect(screen.getByText("Наблюдение включено")).toBeInTheDocument();
});
