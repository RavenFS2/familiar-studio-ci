import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { JarvisPanel } from "./JarvisPanel";
import { jarvisFixture } from "./JarvisPanel.fixture";
import type { JarvisProfile } from "@/lib/jarvisApi";
import { JARVIS_QUERY_KEY } from "@/hooks/useJarvis";
import { projectJarvisQueryKey } from "@/hooks/useProjectJarvis";

const manage = vi.hoisted(() => vi.fn());
vi.mock("@/lib/jarvisApi", () => ({ manageJarvis: manage }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
function mount(profile: JarvisProfile = jarvisFixture, error: Error | null = null) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter basename="/fs" initialEntries={["/fs/"]}>
        <JarvisPanel profile={profile} error={error} onRetry={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
it("keeps a delayed command bound to project A after switching to project B", async () => {
  const client = new QueryClient();
  const ownA: JarvisProfile = { ...jarvisFixture, scope: "project", session_id: "jarvis-a" };
  const ownB: JarvisProfile = { ...jarvisFixture, scope: "project", session_id: "jarvis-b" };
  client.setQueryData(JARVIS_QUERY_KEY, jarvisFixture);
  client.setQueryData(projectJarvisQueryKey(ownB.session_id), ownB);
  let finish!: (profile: JarvisProfile) => void;
  manage.mockImplementationOnce(
    () =>
      new Promise<JarvisProfile>((resolve) => {
        finish = resolve;
      }),
  );
  const tree = (profile: JarvisProfile) => (
    <QueryClientProvider client={client}>
      <MemoryRouter basename="/fs" initialEntries={["/fs/"]}>
        <JarvisPanel profile={profile} onRetry={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree(ownA));
  fireEvent.click(screen.getByRole("button", { name: "Приостановить" }));
  await waitFor(() => expect(manage).toHaveBeenCalledWith("jarvis-a", "pause", {}));
  view.rerender(tree(ownB));
  finish({ ...ownA, paused: true });
  await waitFor(() =>
    expect(client.getQueryData(projectJarvisQueryKey("jarvis-a"))).toEqual({
      ...ownA,
      paused: true,
    }),
  );
  expect(client.getQueryData(projectJarvisQueryKey("jarvis-b"))).toEqual(ownB);
  expect(client.getQueryData(JARVIS_QUERY_KEY)).toEqual(jarvisFixture);
});

it("rejects a response for a different Jarvis without contaminating its cache", async () => {
  manage.mockResolvedValue({ ...jarvisFixture, session_id: "another-jarvis" });
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Приостановить" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Ответ команды не соответствует");
});
it("turns structured project events into readable counts without exposing opaque IDs", async () => {
  const summary = JSON.stringify({
    session_id: "opaque-session",
    title: "Project Alpha",
    phase: "debate",
    tasks: [
      { id: "opaque-task-1", state: "succeeded" },
      { id: "opaque-task-2", state: "failed" },
      { id: "opaque-task-3", state: "cancelled" },
    ],
    errors: ["opaque-error"],
    failed: true,
  });
  const event = { ...jarvisFixture.events[0], summary };
  manage.mockResolvedValue(jarvisFixture);
  mount({ ...jarvisFixture, events: [event] });
  const events = screen.getByRole("region", { name: "События проектов" });
  expect(events).toHaveTextContent("Project Alpha");
  expect(events).toHaveTextContent("Обсуждение совета");
  expect(events).toHaveTextContent("Задачи в событии: 3");
  expect(events).toHaveTextContent("завершено: 1");
  expect(events).toHaveTextContent("с ошибкой: 1");
  expect(events).toHaveTextContent("отменено: 1");
  expect(events).toHaveTextContent("Ошибок в событии: 1");
  expect(events).toHaveTextContent("В проекте произошёл сбой");
  expect(events).not.toHaveTextContent("opaque-");
  expect(events).not.toHaveTextContent("session_id");
  fireEvent.click(within(events).getByRole("button", { name: "Отметить просмотренным" }));
  await waitFor(() =>
    expect(manage).toHaveBeenCalledWith("jarvis-session", "acknowledge", { event_id: "event-1" }),
  );
  expect(event.summary).toBe(summary);
});

it("preserves ordinary event messages", () => {
  mount();
  expect(screen.getByRole("region", { name: "События проектов" })).toHaveTextContent(
    jarvisFixture.events[0].summary,
  );
});

it("shows an exceeded deadline even when the project has no failure or errors", () => {
  mount({
    ...jarvisFixture,
    events: [
      {
        ...jarvisFixture.events[0],
        summary: JSON.stringify({
          phase: "ready",
          failed: false,
          errors: [],
          time_budget_exceeded: true,
        }),
      },
    ],
  });
  const events = screen.getByRole("region", { name: "События проектов" });
  expect(events).toHaveTextContent("Превышен срок проекта");
  expect(events).not.toHaveTextContent("В проекте произошёл сбой");
});

it("handles combined and truncated machine events using the project title", () => {
  mount({
    ...jarvisFixture,
    events: [
      {
        ...jarvisFixture.events[0],
        summary:
          '{"session_id":"hidden-one","phase":"ready","tasks":[],"errors":[],"failed":false}\n{"session_id":"hidden-two","tasks":[',
      },
    ],
  });
  const events = screen.getByRole("region", { name: "События проектов" });
  expect(events).toHaveTextContent("Focus Sprint");
  expect(events).toHaveTextContent("План принят");
  expect(events).toHaveTextContent("Подробности события недоступны");
  expect(events).not.toHaveTextContent("hidden-");
});
it("shows the pinned council, portfolio and honest uncertain delivery status", () => {
  mount();
  expect(screen.getByText("claude-fable-5-1")).toBeInTheDocument();
  expect(screen.getByText("gpt-5.6-sol")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Focus Sprint" })).toHaveAttribute(
    "href",
    "/fs/c/focus-project",
  );
  expect(screen.getByText("Доставка не подтверждена")).toBeInTheDocument();
  expect(screen.getByText(jarvisFixture.memory[0].text)).toBeInTheDocument();
});
it("pauses and acknowledges through the current Jarvis session only", async () => {
  manage.mockResolvedValue(jarvisFixture);
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Приостановить" }));
  await waitFor(() => expect(manage).toHaveBeenCalledWith("jarvis-session", "pause", {}));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Отметить просмотренным" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Отметить просмотренным" }));
  await waitFor(() =>
    expect(manage).toHaveBeenCalledWith("jarvis-session", "acknowledge", { event_id: "event-1" }),
  );
});
it("shows a failed command and a stale snapshot without inventing success", async () => {
  manage.mockRejectedValue(new Error("command failed"));
  mount(jarvisFixture, new Error("refresh failed"));
  expect(screen.getByText(/последний полученный снимок/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Приостановить" }));
  expect(await screen.findByText("command failed")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Приостановить" })).toBeInTheDocument();
});
