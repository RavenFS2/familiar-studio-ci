import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { NewJarvisProjectDialog } from "./NewJarvisProjectDialog";
import { jarvisFixture } from "./JarvisPanel.fixture";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  refetch: vi.fn(),
  hosts: [{ host_id: "ubuntu", name: "Ubuntu", status: "online" }],
  error: null as Error | null,
  pending: false,
}));
vi.mock("@/lib/jarvisApi", () => ({
  createJarvisDiscussion: mocks.create,
  JarvisRequestError: class extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.status = status;
    }
  },
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: mocks.hosts,
    error: mocks.error,
    isPending: mocks.pending,
    refetch: mocks.refetch,
  }),
}));
vi.mock("./WorkspacePicker", () => ({ WorkspacePicker: () => null }));

function mount() {
  const onCreated = vi.fn();
  const onOpenChange = vi.fn();
  const props = { open: true, onCreated, onOpenChange, profile: jarvisFixture };
  return { ...render(<NewJarvisProjectDialog {...props} />), props, onCreated, onOpenChange };
}
function name(value = "Планер") {
  fireEvent.change(screen.getByLabelText("Название проекта"), { target: { value } });
}
function submit() {
  fireEvent.click(screen.getByRole("button", { name: "Начать обсуждение" }));
}
beforeEach(() => {
  vi.clearAllMocks();
  mocks.hosts = [{ host_id: "ubuntu", name: "Ubuntu", status: "online" }];
  mocks.error = null;
  mocks.pending = false;
  mocks.create.mockResolvedValue({ session_id: "project-chat", jarvis: jarvisFixture });
});
afterEach(cleanup);

it("validates a name, an online host and an absolute workspace without creating on open", () => {
  mount();
  expect(screen.getByLabelText("Хост")).toHaveValue("ubuntu");
  expect(screen.getByLabelText("Рабочая папка")).toHaveValue(jarvisFixture.workspace);
  expect(screen.getByRole("button", { name: "Начать обсуждение" })).toBeDisabled();
  name("   ");
  expect(screen.getByRole("button", { name: "Начать обсуждение" })).toBeDisabled();
  name();
  fireEvent.change(screen.getByLabelText("Рабочая папка"), { target: { value: "relative/path" } });
  expect(screen.getByRole("button", { name: "Начать обсуждение" })).toBeDisabled();
  expect(mocks.create).not.toHaveBeenCalled();
});

it("sends only the discussion metadata and calls the navigation callback on success", async () => {
  const view = mount();
  name("  Планер  ");
  submit();
  await waitFor(() =>
    expect(view.onCreated).toHaveBeenCalledWith({
      session_id: "project-chat",
      jarvis: jarvisFixture,
    }),
  );
  expect(mocks.create).toHaveBeenCalledWith({
    request_id: expect.any(String),
    title: "Планер",
    host_id: "ubuntu",
    workspace: jarvisFixture.workspace,
  });
  expect(view.onOpenChange).toHaveBeenCalledWith(false);
});

it("prevents a second submission while the first request is pending", async () => {
  let resolve!: (result: unknown) => void;
  mocks.create.mockImplementation(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  mount();
  name();
  const form = screen.getByLabelText("Название проекта").closest("form")!;
  fireEvent.submit(form);
  fireEvent.submit(form);
  expect(mocks.create).toHaveBeenCalledTimes(1);
  expect(screen.getByLabelText("Название проекта")).toBeDisabled();
  await act(async () => resolve({ session_id: "project-chat", jarvis: jarvisFixture }));
});

it("retains the exact ambiguous request across close/reopen and retries even if the host went offline", async () => {
  mocks.create.mockRejectedValueOnce(new Error("network lost"));
  const view = mount();
  name();
  submit();
  await screen.findByRole("alert");
  const request = mocks.create.mock.calls[0][0];
  expect(screen.getByLabelText("Название проекта")).toBeDisabled();
  view.rerender(<NewJarvisProjectDialog {...view.props} open={false} />);
  mocks.hosts[0].status = "offline";
  view.rerender(<NewJarvisProjectDialog {...view.props} />);
  expect(screen.getByLabelText("Название проекта")).toHaveValue("Планер");
  fireEvent.click(screen.getByRole("button", { name: "Повторить запрос" }));
  await waitFor(() => expect(view.onCreated).toHaveBeenCalledTimes(1));
  expect(mocks.create.mock.calls[1][0]).toEqual(request);
});

it("allows correction after a proven validation rejection and uses a fresh request ID", async () => {
  const { JarvisRequestError } = await import("@/lib/jarvisApi");
  mocks.create.mockRejectedValueOnce(new JarvisRequestError("Папка недоступна", 422));
  mount();
  name();
  submit();
  await screen.findByRole("alert");
  expect(screen.getByLabelText("Название проекта")).toBeEnabled();
  const previous = mocks.create.mock.calls[0][0];
  fireEvent.change(screen.getByLabelText("Рабочая папка"), { target: { value: "/home/user/new" } });
  submit();
  await waitFor(() => expect(mocks.create).toHaveBeenCalledTimes(2));
  expect(mocks.create.mock.calls[1][0].request_id).not.toBe(previous.request_id);
  expect(mocks.create.mock.calls[1][0].workspace).toBe("/home/user/new");
});

it.each([401, 403, 409, 500])("keeps status %s bound to the original request", async (status) => {
  const { JarvisRequestError } = await import("@/lib/jarvisApi");
  mocks.create.mockRejectedValueOnce(new JarvisRequestError("Запрос не подтверждён", status));
  mount();
  name();
  submit();
  await screen.findByRole("alert");
  expect(screen.getByLabelText("Название проекта")).toBeDisabled();
  const previous = mocks.create.mock.calls[0][0];
  fireEvent.click(screen.getByRole("button", { name: "Повторить запрос" }));
  await waitFor(() => expect(mocks.create).toHaveBeenCalledTimes(2));
  expect(mocks.create.mock.calls[1][0]).toEqual(previous);
});

it("starts a blank form with a new ID only after successful creation", async () => {
  const view = mount();
  name();
  submit();
  await waitFor(() => expect(view.onCreated).toHaveBeenCalledTimes(1));
  view.rerender(<NewJarvisProjectDialog {...view.props} open={false} />);
  view.rerender(<NewJarvisProjectDialog {...view.props} />);
  expect(screen.getByLabelText("Название проекта")).toHaveValue("");
  name("Другой проект");
  submit();
  await waitFor(() => expect(view.onCreated).toHaveBeenCalledTimes(2));
  expect(mocks.create.mock.calls[1][0].request_id).not.toBe(
    mocks.create.mock.calls[0][0].request_id,
  );
});

it("shows host loading and recovery and refuses an offline host", () => {
  mocks.pending = true;
  const view = mount();
  expect(screen.getByRole("status")).toHaveTextContent("Загружаю хосты");
  mocks.pending = false;
  mocks.error = new Error("offline");
  view.rerender(<NewJarvisProjectDialog {...view.props} />);
  fireEvent.click(screen.getByRole("button", { name: "Обновить хосты" }));
  expect(mocks.refetch).toHaveBeenCalledTimes(1);
  mocks.error = null;
  mocks.hosts[0].status = "offline";
  view.rerender(<NewJarvisProjectDialog {...view.props} />);
  name();
  expect(screen.getByRole("button", { name: "Начать обсуждение" })).toBeDisabled();
  expect(screen.getByRole("status")).toHaveTextContent("Хост не подключён");
});
