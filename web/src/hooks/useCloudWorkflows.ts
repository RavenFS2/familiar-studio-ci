/**
 * TanStack Query hooks over the cloud workflow SDK. List/detail poll only
 * while a mounted consumer is on screen and the task is non-terminal — never
 * from the app shell. Create invalidates the project list so an ambiguous
 * durable record appears even when POST returns 409.
 */

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { listProjects, type Project } from "@/lib/projectsApi";
import {
  CLOUD_PROVIDER_JULES,
  CloudWorkflowApiError,
  createCloudTask,
  getCloudProviderStatus,
  getCloudTask,
  listCloudEvents,
  listCloudTasks,
  previewCloudArtifact,
  type CloudArtifactPreview,
  type CloudEventList,
  type CloudProviderStatus,
  type CloudTask,
  type CloudWorkflowState,
  type CreateCloudWorkflowRequest,
} from "@/lib/cloudWorkflowsApi";
import { isTerminalCloudState } from "@/lib/cloudWorkflowDisplay";

export const CLOUD_PROJECTS_KEY = ["cloud-projects"] as const;

export function cloudProviderKey(name: string = CLOUD_PROVIDER_JULES): readonly unknown[] {
  return ["cloud-provider", name];
}

export function cloudTasksKey(projectId: string): readonly unknown[] {
  return ["cloud-tasks", projectId];
}

export function cloudTaskKey(projectId: string, taskId: string): readonly unknown[] {
  return ["cloud-task", projectId, taskId];
}

export function cloudEventsKey(projectId: string, taskId: string): readonly unknown[] {
  return ["cloud-events", projectId, taskId];
}

export function cloudEventsTerminalSyncKey(projectId: string, taskId: string): readonly unknown[] {
  return ["cloud-events-terminal-sync", projectId, taskId];
}

/**
 * Invalidate events exactly once after a live task becomes terminal so the
 * final completion event/artifact cannot remain stale after polling stops.
 */
export function consumeTerminalEventsRefetch(
  queryClient: QueryClient,
  projectId: string,
  taskId: string,
): boolean {
  const markerKey = cloudEventsTerminalSyncKey(projectId, taskId);
  if (queryClient.getQueryData(markerKey) === true) return false;
  queryClient.setQueryData(markerKey, true);
  void queryClient.invalidateQueries({ queryKey: cloudEventsKey(projectId, taskId) });
  return true;
}

export function cloudEventsPollInterval(
  taskState: CloudWorkflowState | undefined,
  poll: boolean,
): number | false {
  if (!poll) return false;
  if (taskState != null && isTerminalCloudState(taskState)) return false;
  return DETAIL_POLL_MS;
}

export function cloudArtifactPreviewKey(
  projectId: string,
  taskId: string,
  artifactId: string,
): readonly unknown[] {
  return ["cloud-artifact-preview", projectId, taskId, artifactId];
}

export const LIST_POLL_MS = 15_000;
export const DETAIL_POLL_MS = 5_000;

export function cloudListPollInterval(tasks: CloudTask[] | undefined): number | false {
  if (!tasks?.some((task) => !isTerminalCloudState(task.state))) return false;
  return LIST_POLL_MS;
}

export function cloudDetailPollInterval(task: CloudTask | undefined): number | false {
  if (!task || isTerminalCloudState(task.state)) return false;
  return DETAIL_POLL_MS;
}

export function useCloudProjects() {
  return useQuery<Project[]>({
    queryKey: CLOUD_PROJECTS_KEY,
    queryFn: listProjects,
    staleTime: 30_000,
  });
}

export function useCloudProviderStatus(providerName: string = CLOUD_PROVIDER_JULES) {
  return useQuery<CloudProviderStatus>({
    queryKey: cloudProviderKey(providerName),
    queryFn: () => getCloudProviderStatus(providerName),
    staleTime: 30_000,
  });
}

export function useCloudTasks(projectId: string | undefined) {
  return useQuery<CloudTask[]>({
    queryKey: cloudTasksKey(projectId ?? ""),
    queryFn: () => listCloudTasks(projectId as string),
    enabled: Boolean(projectId),
    staleTime: 5_000,
    refetchInterval: (query) => cloudListPollInterval(query.state.data),
  });
}

export function useCloudTask(projectId: string | undefined, taskId: string | undefined) {
  return useQuery<CloudTask>({
    queryKey: cloudTaskKey(projectId ?? "", taskId ?? ""),
    queryFn: () => getCloudTask(projectId as string, taskId as string),
    enabled: Boolean(projectId && taskId),
    refetchInterval: (query) => cloudDetailPollInterval(query.state.data),
  });
}

export function useCloudEvents(
  projectId: string | undefined,
  taskId: string | undefined,
  options?: { poll?: boolean; taskState?: CloudWorkflowState },
) {
  const queryClient = useQueryClient();
  const poll = options?.poll !== false;
  const taskState = options?.taskState;
  const observedLiveRef = useRef(false);

  const query = useQuery<CloudEventList>({
    queryKey: cloudEventsKey(projectId ?? "", taskId ?? ""),
    queryFn: () => listCloudEvents(projectId as string, taskId as string),
    enabled: Boolean(projectId && taskId),
    refetchInterval: cloudEventsPollInterval(taskState, poll),
  });

  useEffect(() => {
    if (!projectId || !taskId) return;
    if (taskState != null && !isTerminalCloudState(taskState)) {
      observedLiveRef.current = true;
      return;
    }
    if (taskState == null || !isTerminalCloudState(taskState)) return;
    if (!observedLiveRef.current) return;
    observedLiveRef.current = false;
    consumeTerminalEventsRefetch(queryClient, projectId, taskId);
  }, [taskState, projectId, taskId, queryClient]);

  return query;
}

export function useCloudArtifactPreview(
  projectId: string | undefined,
  taskId: string | undefined,
  artifactId: string | undefined,
  enabled = true,
) {
  return useQuery<CloudArtifactPreview>({
    queryKey: cloudArtifactPreviewKey(projectId ?? "", taskId ?? "", artifactId ?? ""),
    queryFn: () =>
      previewCloudArtifact(projectId as string, taskId as string, artifactId as string),
    enabled: Boolean(enabled && projectId && taskId && artifactId),
    staleTime: 60_000,
  });
}

export function useCreateCloudTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      projectId,
      input,
    }: {
      projectId: string;
      input: Omit<CreateCloudWorkflowRequest, "provider" | "output_mode">;
    }) => createCloudTask(projectId, input),
    onSettled: (_data, _error, variables) => {
      // Always refetch: a 409 cloud_create_ambiguous still persisted a row.
      void queryClient.invalidateQueries({ queryKey: cloudTasksKey(variables.projectId) });
    },
    onSuccess: (task) => {
      queryClient.setQueryData(cloudTaskKey(task.project_id, task.id), task);
    },
  });
}

export function isCloudWorkflowApiError(error: unknown): error is CloudWorkflowApiError {
  return error instanceof CloudWorkflowApiError;
}
