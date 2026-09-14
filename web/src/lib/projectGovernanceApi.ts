import { authenticatedFetch } from "./identity";

export interface ProjectMember {
  id: string;
  role: "product" | "technical" | "delivery" | "manager" | "worker";
  charter: string;
  route: string;
  provider_family: string;
  model?: string | null;
  scope: string;
  supervisor_id?: string | null;
  session_id: string | null;
  memory: string[];
}

export interface ProjectGovernance {
  root_session_id: string;
  revision: number;
  phase: "blind" | "debate" | "ready";
  passport: Record<string, string>;
  members: ProjectMember[];
  limits: {
    max_active: number;
    max_dispatches: number;
    max_per_account: number;
    time_budget_seconds?: number;
  };
  proposals: Record<string, string>;
  discussion: { id: string; member_id: string; text: string; objection: boolean }[];
  decision: { summary: string; resolutions: Record<string, string> } | null;
  reservations: Record<string, { member_id: string; status: string }>;
  server_time?: number;
  timing?: { started_at: number; deadline_at: number | null };
  member_runtime?: Record<string, { session_id: string | null; status: string }>;
}

export async function getProjectGovernance(
  sessionId: string,
  signal?: AbortSignal,
): Promise<ProjectGovernance | null> {
  const response = await authenticatedFetch(
    `/v1/project-governance/${encodeURIComponent(sessionId)}`,
    { signal },
  );
  if (!response.ok) throw new Error(`Project team request failed (${response.status})`);
  return response.json();
}
