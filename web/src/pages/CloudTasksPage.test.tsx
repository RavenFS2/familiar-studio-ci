import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CloudTasksPage } from "./CloudTasksPage";
import * as hooks from "@/hooks/useCloudWorkflows";
import {
  CloudWorkflowApiError,
  type CloudProviderStatus,
  type CloudTask,
} from "@/lib/cloudWorkflowsApi";
import type { Project } from "@/lib/projectsApi";

vi.mock("@/hooks/useCloudWorkflows", () => ({
  useCloudProviderStatus: vi.fn(),
  useCloudProjects: vi.fn(),
  useCloudTasks: vi.fn(),
  useCreateCloudTask: vi.fn(),
}));

vi.mock("@/components/cloud/CreateCloudTaskForm", () => ({
  CreateCloudTaskForm: ({ open, projectName }: { open: boolean; projectName: string }) =>
    open ? <div data-testid="cloud-create-dialog-open">{projectName}</div> : null,
}));

const READY: CloudProviderStatus = {
  provider: "jules",
  configured: true,
  status: "ready",
  workflow: "patch_only",
  capabilities: {
    private_github: true,
    polling: true,
    streaming: false,
    cancel: false,
    patch: true,
    branch: false,
    pull_request: false,
    artifacts: true,
    logs: true,
  },
};

const PROJECT: Project = { id: "proj_1", name: "Cloud" };

const TASK: CloudTask = {
  id: "task_1",
  object: "cloud.task",
  project_id: "proj_1",
  provider: "jules",
  source_id: "sources/github/acme/repo",
  starting_branch: "main",
  base_sha: null,
  state: "queued",
  provider_task_id: null,
  web_url: null,
  error_code: null,
  error: null,
  created_at: 100,
  updated_at: 100,
  terminal_at: null,
};

function queryResult<T>(data: T, extra: { isLoading?: boolean; isError?: boolean } = {}) {
  return {
    data,
    isLoading: extra.isLoading ?? false,
    isError: extra.isError ?? false,
    refetch: vi.fn(),
  };
}

function renderPage(path = "/cloud/proj_1") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/cloud" element={<CloudTasksPage />} />
        <Route path="/cloud/:projectId" element={<CloudTasksPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.mocked(hooks.useCloudProviderStatus).mockReturnValue(
    queryResult(READY) as unknown as ReturnType<typeof hooks.useCloudProviderStatus>,
  );
  vi.mocked(hooks.useCloudProjects).mockReturnValue(
    queryResult([PROJECT]) as unknown as ReturnType<typeof hooks.useCloudProjects>,
  );
  vi.mocked(hooks.useCloudTasks).mockReturnValue(
    queryResult([TASK]) as unknown as ReturnType<typeof hooks.useCloudTasks>,
  );
  vi.mocked(hooks.useCreateCloudTask).mockReturnValue({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    error: null,
  } as unknown as ReturnType<typeof hooks.useCreateCloudTask>);
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("CloudTasksPage", () => {
  it("lists project-bound tasks and explains patch-only output", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "Cloud workflows" })).toBeInTheDocument();
    expect(screen.getByTestId("cloud-tasks-page")).toHaveTextContent(
      /does not open a pull request/i,
    );
    expect(screen.getByTestId("cloud-task-row")).toHaveAttribute("href", "/cloud/proj_1/task_1");
    expect(screen.getByTestId("cloud-new-task")).not.toBeDisabled();
  });

  it("keeps create disabled until a ready provider and project are selected", () => {
    vi.mocked(hooks.useCloudProviderStatus).mockReturnValue(
      queryResult({
        ...READY,
        configured: false,
        status: "not_configured",
      }) as unknown as ReturnType<typeof hooks.useCloudProviderStatus>,
    );
    renderPage();
    expect(screen.getByTestId("cloud-new-task")).toBeDisabled();
  });

  it("opens the create form for the selected project", () => {
    renderPage();
    fireEvent.click(screen.getByTestId("cloud-new-task"));
    expect(screen.getByTestId("cloud-create-dialog-open")).toHaveTextContent("Cloud");
  });

  it("asks the user to pick a project on /cloud", () => {
    renderPage("/cloud");
    expect(screen.getByTestId("cloud-select-project")).toBeInTheDocument();
    expect(screen.getByTestId("cloud-new-task")).toBeDisabled();
  });

  it("maps unauthorized list errors to sign-in copy", () => {
    vi.mocked(hooks.useCloudTasks).mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new CloudWorkflowApiError("unauth", 401, "unauthorized"),
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof hooks.useCloudTasks>);
    renderPage();
    expect(screen.getByTestId("cloud-tasks-error")).toHaveTextContent(/sign in/i);
  });
});
