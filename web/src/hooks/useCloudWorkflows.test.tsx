import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/cloudWorkflowsApi";
import {
  DETAIL_POLL_MS,
  LIST_POLL_MS,
  cloudDetailPollInterval,
  cloudEventsKey,
  cloudEventsPollInterval,
  cloudListPollInterval,
  cloudTaskKey,
  cloudTasksKey,
  consumeTerminalEventsRefetch,
  useCloudEvents,
  useCloudProviderStatus,
  useCloudTask,
  useCloudTasks,
  useCreateCloudTask,
} from "./useCloudWorkflows";

vi.mock("@/lib/cloudWorkflowsApi", async () => {
  const actual = await vi.importActual<typeof api>("@/lib/cloudWorkflowsApi");
  return {
    ...actual,
    getCloudProviderStatus: vi.fn(),
    listCloudTasks: vi.fn(),
    getCloudTask: vi.fn(),
    createCloudTask: vi.fn(),
    listCloudEvents: vi.fn(),
    previewCloudArtifact: vi.fn(),
  };
});

const TASK: api.CloudTask = {
  id: "task_1",
  object: "cloud.task",
  project_id: "proj_1",
  provider: "jules",
  source_id: "sources/github/acme/repo",
  starting_branch: "main",
  base_sha: null,
  state: "queued",
  provider_task_id: "prov_1",
  web_url: null,
  error_code: null,
  error: null,
  created_at: 100,
  updated_at: 100,
  terminal_at: null,
};

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false },
      mutations: { retry: false },
    },
  });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  return { queryClient, wrapper };
}

beforeEach(() => {
  vi.mocked(api.getCloudProviderStatus).mockResolvedValue({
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
  });
  vi.mocked(api.listCloudTasks).mockResolvedValue([TASK]);
  vi.mocked(api.getCloudTask).mockResolvedValue(TASK);
  vi.mocked(api.createCloudTask).mockResolvedValue(TASK);
  vi.mocked(api.listCloudEvents).mockResolvedValue({ object: "list", data: [], has_more: false });
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("useCloudProviderStatus", () => {
  it("returns sanitized provider status", async () => {
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useCloudProviderStatus(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.configured).toBe(true);
    expect(result.current.data?.workflow).toBe("patch_only");
  });
});

describe("useCloudTasks", () => {
  it("does not fetch without a project id", async () => {
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useCloudTasks(undefined), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
    expect(api.listCloudTasks).not.toHaveBeenCalled();
  });

  it("lists tasks for a project", async () => {
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useCloudTasks("proj_1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.[0].id).toBe("task_1");
  });
});

describe("useCloudTask", () => {
  it("loads one task", async () => {
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useCloudTask("proj_1", "task_1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.state).toBe("queued");
  });
});

describe("useCreateCloudTask", () => {
  it("invalidates the project list even when create fails as ambiguous", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    vi.mocked(api.createCloudTask).mockRejectedValueOnce(
      new api.CloudWorkflowApiError("unknown", 409, "cloud_create_ambiguous"),
    );
    const { result } = renderHook(() => useCreateCloudTask(), { wrapper });
    await expect(
      result.current.mutateAsync({
        projectId: "proj_1",
        input: { source_id: "s", starting_branch: "main", prompt: "Fix" },
      }),
    ).rejects.toMatchObject({ code: "cloud_create_ambiguous" });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: cloudTasksKey("proj_1") });
  });

  it("caches the created task on success", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const { result } = renderHook(() => useCreateCloudTask(), { wrapper });
    await result.current.mutateAsync({
      projectId: "proj_1",
      input: { source_id: "s", starting_branch: "main", prompt: "Fix" },
    });
    expect(queryClient.getQueryData(cloudTaskKey("proj_1", "task_1"))).toEqual(TASK);
  });
});

describe("poll intervals", () => {
  it("polls the list only while a non-terminal task exists", () => {
    expect(cloudListPollInterval([TASK])).toBe(LIST_POLL_MS);
    expect(cloudListPollInterval([{ ...TASK, state: "completed" }])).toBe(false);
    expect(cloudListPollInterval([])).toBe(false);
  });

  it("polls detail only while the task is live", () => {
    expect(cloudDetailPollInterval(TASK)).toBe(DETAIL_POLL_MS);
    expect(cloudDetailPollInterval({ ...TASK, state: "create_ambiguous" })).toBe(false);
    expect(cloudDetailPollInterval(undefined)).toBe(false);
  });

  it("stops events polling once the task is terminal", () => {
    expect(cloudEventsPollInterval("running", true)).toBe(DETAIL_POLL_MS);
    expect(cloudEventsPollInterval("completed", true)).toBe(false);
    expect(cloudEventsPollInterval("running", false)).toBe(false);
  });
});

describe("terminal events refetch", () => {
  it("invalidates events exactly once per task", () => {
    const { queryClient } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    expect(consumeTerminalEventsRefetch(queryClient, "proj_1", "task_1")).toBe(true);
    expect(consumeTerminalEventsRefetch(queryClient, "proj_1", "task_1")).toBe(false);
    expect(consumeTerminalEventsRefetch(queryClient, "proj_1", "task_1")).toBe(false);
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: cloudEventsKey("proj_1", "task_1") });
  });

  it("refetches events exactly once when a live task becomes terminal, then stops", async () => {
    const { wrapper } = makeWrapper();
    const { result, rerender } = renderHook(
      ({ state }: { state: api.CloudWorkflowState }) =>
        useCloudEvents("proj_1", "task_1", { taskState: state }),
      { wrapper, initialProps: { state: "running" as api.CloudWorkflowState } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.listCloudEvents).toHaveBeenCalledTimes(1);

    rerender({ state: "completed" });
    await waitFor(() => expect(api.listCloudEvents).toHaveBeenCalledTimes(2));

    rerender({ state: "completed" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.listCloudEvents).toHaveBeenCalledTimes(2);
  });

  it("does not extra-refetch when the task is already terminal on first load", async () => {
    const { wrapper } = makeWrapper();
    const { result, rerender } = renderHook(
      ({ state }: { state: api.CloudWorkflowState }) =>
        useCloudEvents("proj_1", "task_1", { taskState: state }),
      { wrapper, initialProps: { state: "completed" as api.CloudWorkflowState } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.listCloudEvents).toHaveBeenCalledTimes(1);
    rerender({ state: "completed" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.listCloudEvents).toHaveBeenCalledTimes(1);
  });
});
