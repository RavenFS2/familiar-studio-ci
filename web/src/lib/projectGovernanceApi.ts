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
  delivery_proposal?: DeliveryProposal;
  work_queue?: AdaptiveDeliveryGraph | null;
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

export interface DeliveryProposal {
  request_digest: string;
  outcome: string;
  contract_version: number;
  changes: { node_id: string; before: Record<string, unknown>; after: Record<string, unknown> }[];
}

export async function rejectDeliveryProposal(sessionId: string, revision: number): Promise<void> {
  const response = await authenticatedFetch(
    `/v1/project-governance/${encodeURIComponent(sessionId)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "queue_reject_proposal",
        payload: {},
        expected_revision: revision,
      }),
    },
  );
  if (!response.ok) throw new Error(`Предложение не отклонено (${response.status})`);
}

export interface DeliveryNode {
  id: string;
  member_id: string;
  task_id: string;
  state: string;
  role?: string;
  reason?: string;
  check_id?: string;
  accepted_digest?: string;
  route?: string;
  observed_model?: string | null;
  claimed_at?: number;
  started_at?: number;
  completed_at?: number;
  repair_of?: string;
  delivery?: { write_scope: string[] };
}

export interface AdaptiveDeliveryGraph {
  version: number;
  graph_version: number;
  paused: boolean;
  blocked_reason?: string;
  contract: {
    version: number;
    outcome: string;
    integration_owner: string;
    first_milestone: string;
    quality_floor: { id: string; criterion: string; minimum: number }[];
    milestones: { id: string; outcome: string }[];
  };
  nodes: Record<string, DeliveryNode>;
  gate_tasks?: Record<string, DeliveryNode>;
  task_history?: DeliveryNode[];
  integration_queue: { id: string; node_id: string; state: string; expected_base?: string }[];
  accepted_milestones: string[];
  accepted_digest?: string;
  time_to_accepted_s?: number;
  time_to_first_accepted_s?: number;
  scheduling?: { marginal_gain_s: Record<string, number>; reasons: Record<string, string> };
  forecast?: {
    range_s: number[];
    confidence: number;
    critical_path: string[];
    basis: string;
    assumptions?: string[];
  };
}

export async function pauseDelivery(
  sessionId: string,
  paused: boolean,
  revision: number,
): Promise<void> {
  const response = await authenticatedFetch(
    `/v1/project-governance/${encodeURIComponent(sessionId)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "queue_pause",
        payload: { paused },
        expected_revision: revision,
      }),
    },
  );
  if (!response.ok) throw new Error(`Пауза не применена (${response.status})`);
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
