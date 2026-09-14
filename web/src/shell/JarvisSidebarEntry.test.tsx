import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { JarvisSidebarEntry } from "./JarvisSidebarEntry";

const api = vi.hoisted(() => ({ getJarvis: vi.fn(), activateJarvis: vi.fn() }));
vi.mock("@/lib/jarvisApi", () => api);
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [{ host_id: "ubuntu", name: "Ubuntu", status: "online" }],
    isPending: false,
    error: null,
  }),
}));
vi.mock("./WorkspacePicker", () => ({
  WorkspacePicker: ({ onSelect }: { onSelect: (path: string) => void }) => (
    <button type="button" onClick={() => onSelect("/home/user/jarvis")}>
      Select folder
    </button>
  ),
}));
const empty = {
  session_id: null,
  model: "claude-fable-5-1",
  council: [],
  memory: [],
  projects: [],
  events: [],
  paused: false,
};
function Location() {
  return <div data-testid="location">{useLocation().pathname}</div>;
}
function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter basename="/fs" initialEntries={["/fs/"]}>
        <JarvisSidebarEntry />
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
beforeEach(() => {
  vi.clearAllMocks();
  api.getJarvis.mockResolvedValue(empty);
});
afterEach(cleanup);

it("does not activate until opened and reuses the permanent chat with router basename", async () => {
  api.getJarvis.mockResolvedValue({ ...empty, session_id: "jarvis-session" });
  mount();
  expect(api.activateJarvis).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: /Джарвис/ }));
  await waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent("/c/jarvis-session"),
  );
  expect(api.activateJarvis).not.toHaveBeenCalled();
});

it("activates only after an online host and workspace are selected", async () => {
  api.activateJarvis.mockResolvedValue({ ...empty, session_id: "new-jarvis" });
  mount();
  fireEvent.click(screen.getByRole("button", { name: /Джарвис/ }));
  expect(await screen.findByRole("button", { name: "Открыть диалог" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Хост"), { target: { value: "ubuntu" } });
  fireEvent.click(screen.getByRole("button", { name: "Выбрать папку" }));
  fireEvent.click(screen.getByRole("button", { name: "Select folder" }));
  fireEvent.click(screen.getByRole("button", { name: "Открыть диалог" }));
  await waitFor(() =>
    expect(api.activateJarvis.mock.calls[0]?.[0]).toEqual({
      host_id: "ubuntu",
      workspace: "/home/user/jarvis",
    }),
  );
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/c/new-jarvis"));
});

it("shows a read failure without creating a replacement session", async () => {
  api.getJarvis.mockRejectedValue(new Error("offline"));
  mount();
  fireEvent.click(screen.getByRole("button", { name: /Джарвис/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("offline");
  expect(api.activateJarvis).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Повторить" })).toBeInTheDocument();
});
