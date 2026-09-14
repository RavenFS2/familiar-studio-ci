import { authenticatedFetch } from "./identity";

export interface JarvisProfile {
  scope?: "global" | "project";
  project_title?: string;
  global_session_id?: string;
  session_id: string | null;
  host_id: string | null;
  workspace: string | null;
  model: string;
  council: { role: string; model: string }[];
  memory: { id: string; text: string; created_at: number }[];
  projects: {
    session_id: string;
    title: string;
    workspace: string;
    host_id: string | null;
    phase: string | null;
    jarvis_session_id?: string | null;
    council_session_id?: string | null;
  }[];
  events: {
    id: string;
    project_session_id: string;
    kind: string;
    summary: string;
    status: "pending" | "dispatching" | "delivered" | "uncertain" | "exhausted" | "acknowledged";
    created_at: number;
    attempts: number;
  }[];
  paused: boolean;
}

export class JarvisRequestError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "JarvisRequestError";
    this.status = status;
  }
}

async function request<T = JarvisProfile>(path: string, options?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(path, options);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new JarvisRequestError(
      typeof body?.detail === "string" ? body.detail : `Джарвис недоступен (${response.status})`,
      response.status,
    );
  }
  return response.json();
}
export function getJarvis(signal?: AbortSignal, sessionId?: string) {
  return request(
    sessionId ? `/v1/jarvis?session_id=${encodeURIComponent(sessionId)}` : "/v1/jarvis",
    { signal },
  );
}
export interface JarvisDiscussionInput {
  request_id: string;
  title: string;
  host_id: string;
  workspace: string;
}
export interface JarvisDiscussionResult {
  session_id: string;
  jarvis: JarvisProfile;
}
export function createJarvisDiscussion(input: JarvisDiscussionInput) {
  return request<JarvisDiscussionResult>("/v1/jarvis/discussions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
}
export function activateJarvis(input: { host_id: string; workspace: string }) {
  return request("/v1/jarvis", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
}
export function manageJarvis(
  sessionId: string,
  action: "pause" | "resume" | "acknowledge",
  payload: Record<string, string> = {},
) {
  return request(`/v1/jarvis/${encodeURIComponent(sessionId)}/manage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, payload }),
  });
}
