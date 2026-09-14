import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CloudTaskDetailPage } from "./CloudTaskDetailPage";
import * as hooks from "@/hooks/useCloudWorkflows";
import {
  CloudWorkflowApiError,
  type CloudEventList,
  type CloudProviderStatus,
  type CloudTask,
} from "@/lib/cloudWorkflowsApi";

vi.mock("@/hooks/useCloudWorkflows", () => ({
  useCloudProviderStatus: vi.fn(),
  useCloudTask: vi.fn(),
  useCloudEvents: vi.fn(),
  useCloudArtifactPreview: vi.fn(),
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

function task(overrides: Partial<CloudTask> = {}): CloudTask {
  return {
    id: "task_1",
    object: "cloud.task",
    project_id: "proj_1",
    provider: "jules",
    source_id: "sources/github/acme/repo",
    starting_branch: "main",
    base_sha: "abc1234",
    state: "running",
    provider_task_id: "prov_1",
    web_url: "https://jules.google.com/t/1",
    error_code: null,
    error: null,
    created_at: 100,
    updated_at: 110,
    terminal_at: null,
    ...overrides,
  };
}

const EVENTS: CloudEventList = {
  object: "list",
  has_more: false,
  data: [
    {
      id: "evt_1",
      object: "cloud.event",
      provider_event_id: "event-1",
      occurred_at: 101,
      originator: "agent",
      description: "Patch ready",
      artifacts: [
        {
          id: "art_1",
          object: "cloud.artifact",
          kind: "patch",
          media_type: "text/x-diff",
          base_commit: null,
          checksum: "abc",
          byte_size: 4,
          created_at: 101,
        },
      ],
    },
  ],
};

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={["/cloud/proj_1/task_1"]}>
      <Routes>
        <Route path="/cloud/:projectId/:taskId" element={<CloudTaskDetailPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.mocked(hooks.useCloudProviderStatus).mockReturnValue({
    data: READY,
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof hooks.useCloudProviderStatus>);
  vi.mocked(hooks.useCloudTask).mockReturnValue({
    data: task(),
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof hooks.useCloudTask>);
  vi.mocked(hooks.useCloudEvents).mockReturnValue({
    data: EVENTS,
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof hooks.useCloudEvents>);
});

describe("CloudTaskDetailPage", () => {
  it("shows truthful running progress, events, and unsupported cancel", () => {
    renderDetail();
    expect(screen.getByTestId("cloud-task-detail")).toBeInTheDocument();
    expect(screen.getByTestId("cloud-live-status")).toHaveTextContent(
      /does not estimate a percent/i,
    );
    expect(screen.getByTestId("cloud-cancel")).toBeDisabled();
    expect(screen.getByTestId("cloud-cancel-help")).toHaveTextContent(/cannot cancel/i);
    expect(screen.getByTestId("cloud-task-detail")).toHaveTextContent(
      /will not create a pull request/i,
    );
    expect(screen.getByTestId("cloud-events")).toHaveTextContent("Patch ready");
    expect(
      screen.getByTestId("cloud-lifecycle").querySelector('[aria-current="step"]'),
    ).toHaveAttribute("data-step", "running");
    expect(screen.getByTestId("cloud-task-detail").textContent?.toLowerCase()).not.toContain(
      "secret",
    );
    expect(screen.queryByText(/Fix the focused test/)).toBeNull();
  });

  it("renders quota/auth/ambiguous failures from durable task state", () => {
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({
        state: "create_ambiguous",
        error_code: "cloud_create_ambiguous",
        error: "Provider creation outcome is unknown",
      }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    expect(screen.getByTestId("cloud-task-error")).toHaveTextContent(/did not retry/i);
    expect(screen.queryByTestId("cloud-live-status")).toBeNull();
  });

  it("maps quota error codes on failed tasks", () => {
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({
        state: "failed",
        error_code: "cloud_quota_refused",
        error: "Provider quota refused the task",
      }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    expect(screen.getByTestId("cloud-task-error")).toHaveTextContent(/quota/i);
    expect(screen.getByTestId("cloud-task-detail").textContent).not.toContain(
      "Provider quota refused the task",
    );
  });

  it("never renders raw task.error when error_code is unknown", () => {
    const leaked = "Bearer tok_live_jules leaked from provider internals";
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({
        state: "failed",
        error_code: "jules_internal_dump",
        error: leaked,
      }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    const banner = screen.getByTestId("cloud-task-error");
    expect(banner).toHaveTextContent(/cloud workflow request failed/i);
    expect(screen.getByTestId("cloud-task-detail").textContent).not.toContain(leaked);
    expect(document.body.textContent).not.toContain(leaked);
  });

  it("never renders raw task.error when error_code is absent", () => {
    const leaked = "secret_ref=env:JULES_API_KEY stack at /opt/jules/worker";
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({
        state: "failed",
        error_code: null,
        error: leaked,
      }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    const banner = screen.getByTestId("cloud-task-error");
    expect(banner).toHaveTextContent(/cloud workflow request failed/i);
    expect(screen.getByTestId("cloud-task-detail").textContent).not.toContain(leaked);
    expect(document.body.textContent).not.toContain(leaked);
  });

  it("maps missing-task fetch errors without inventing a cancel action", () => {
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new CloudWorkflowApiError("missing", 404, "not_found"),
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    expect(screen.getByTestId("cloud-task-missing")).toHaveTextContent(/not found/i);
    expect(screen.queryByTestId("cloud-cancel")).toBeNull();
  });

  it("describes the disabled cancel control", () => {
    renderDetail();
    expect(screen.getByTestId("cloud-cancel")).toHaveAttribute(
      "aria-describedby",
      "cloud-cancel-help",
    );
  });

  it("passes live task state so events can do one final refetch on terminal", () => {
    renderDetail();
    expect(hooks.useCloudEvents).toHaveBeenCalledWith(
      "proj_1",
      "task_1",
      expect.objectContaining({ poll: true, taskState: "running" }),
    );
  });

  it("stops event polling when the task is already terminal", () => {
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({ state: "completed" }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    expect(hooks.useCloudEvents).toHaveBeenCalledWith(
      "proj_1",
      "task_1",
      expect.objectContaining({ poll: false, taskState: "completed" }),
    );
  });

  it("does not render a non-https provider web_url", () => {
    vi.mocked(hooks.useCloudTask).mockReturnValue({
      data: task({ web_url: "javascript:alert(1)" }),
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudTask>);
    renderDetail();
    expect(screen.queryByRole("link", { name: /open in jules/i })).toBeNull();
  });
});
