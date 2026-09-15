/**
 * Typed client for the OpenAPI `cloud_workflows` tag
 * (`omnigent/server/routes/cloud_workflows.py`).
 *
 * This is the frontend SDK surface for the already-existing backend API:
 * provider status, project-bound create/list/get, bounded event metadata,
 * and bounded artifact preview/download. Request/response shapes match the
 * wire JSON (snake_case). Unknown keys — especially anything named like a
 * secret — are dropped before values reach the UI.
 */

import { authenticatedFetch } from "./identity";

export const CLOUD_PROVIDER_JULES = "jules" as const;
export const CLOUD_PROVIDER_HOPLITE = "hoplite" as const;

/** Every provider the server names; mirrors `CloudProviderName` in workflow_models.py. */
export type CloudProviderName = typeof CLOUD_PROVIDER_JULES | typeof CLOUD_PROVIDER_HOPLITE;

export const CLOUD_PROVIDER_NAMES: readonly CloudProviderName[] = [
  CLOUD_PROVIDER_JULES,
  CLOUD_PROVIDER_HOPLITE,
];

export const CLOUD_OUTPUT_MODE_PATCH = "patch" as const;
export const CLOUD_OUTPUT_MODE_PULL_REQUEST = "pull_request" as const;

/** What a provider hands back. The server derives it from the provider's capabilities. */
export type CloudOutputMode =
  typeof CLOUD_OUTPUT_MODE_PATCH | typeof CLOUD_OUTPUT_MODE_PULL_REQUEST;
export const CLOUD_ARTIFACT_PREVIEW_DEFAULT_LIMIT = 8192;
export const CLOUD_ARTIFACT_PREVIEW_MAX_LIMIT = 65_536;
export const CLOUD_EVENTS_DEFAULT_LIMIT = 50;
export const CLOUD_EVENTS_MAX_LIMIT = 100;
/** Matches `MAX_CLOUD_PATCH_PAYLOAD` in omnigent.cloud_execution.models. */
export const CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES = 65_536;
export const CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH = 128;

/** Server-owned durable lifecycle, including pre-provider create states. */
export type CloudWorkflowState =
  | "creating"
  | "create_ambiguous"
  | "queued"
  | "planning"
  | "awaiting_approval"
  | "awaiting_input"
  | "running"
  | "paused"
  | "failed"
  | "completed";

export const CLOUD_WORKFLOW_STATES: readonly CloudWorkflowState[] = [
  "creating",
  "create_ambiguous",
  "queued",
  "planning",
  "awaiting_approval",
  "awaiting_input",
  "running",
  "paused",
  "failed",
  "completed",
] as const;

export const CLOUD_TERMINAL_STATES: ReadonlySet<CloudWorkflowState> = new Set([
  "create_ambiguous",
  "failed",
  "completed",
]);

/** Provider feature flags used for admission and UI decisions. */
export interface CloudCapabilities {
  private_github: boolean;
  polling: boolean;
  streaming: boolean;
  cancel: boolean;
  patch: boolean;
  branch: boolean;
  pull_request: boolean;
  artifacts: boolean;
  logs: boolean;
}

export interface CloudProviderStatus {
  provider: string;
  configured: boolean;
  status: string;
  workflow: "patch_only" | "pull_request_only" | string;
  capabilities: CloudCapabilities | null;
}

export interface CloudTask {
  id: string;
  object: "cloud.task";
  project_id: string;
  provider: string;
  source_id: string;
  starting_branch: string;
  base_sha: string | null;
  state: CloudWorkflowState;
  provider_task_id: string | null;
  web_url: string | null;
  error_code: string | null;
  error: string | null;
  created_at: number;
  updated_at: number | null;
  terminal_at: number | null;
}

export interface CloudArtifact {
  id: string;
  object: "cloud.artifact";
  kind: string;
  media_type: string;
  base_commit: string | null;
  checksum: string;
  byte_size: number;
  created_at: number;
}

export interface CloudEvent {
  id: string;
  object: "cloud.event";
  provider_event_id: string;
  occurred_at: number;
  originator: string;
  description: string;
  artifacts: CloudArtifact[];
}

export interface CloudEventList {
  object: "list";
  data: CloudEvent[];
  has_more: boolean;
}

export interface CloudTaskList {
  object: "list";
  data: CloudTask[];
}

export interface CloudArtifactPreview extends CloudArtifact {
  content: string;
  truncated: boolean;
}

export interface CreateCloudWorkflowRequest {
  provider: CloudProviderName;
  source_id: string;
  starting_branch: string;
  prompt: string;
  title?: string | null;
  base_sha?: string | null;
  /** Omitted means "whatever this provider delivers"; the server decides. */
  output_mode?: CloudOutputMode;
}

export class CloudWorkflowApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  constructor(message: string, status: number, code: string | null) {
    super(message);
    this.name = "CloudWorkflowApiError";
    this.status = status;
    this.code = code;
  }
}

const SECRET_KEY = /secret/i;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Drop secret-named keys (and nested objects that only exist to carry them). */
export function stripSecretFields<T>(value: T): T {
  if (Array.isArray(value)) {
    return value.map((item) => stripSecretFields(item)) as T;
  }
  if (!isRecord(value)) return value;
  const out: Record<string, unknown> = {};
  for (const [key, nested] of Object.entries(value)) {
    if (SECRET_KEY.test(key)) continue;
    out[key] = stripSecretFields(nested);
  }
  return out as T;
}

function asString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function isCloudState(value: unknown): value is CloudWorkflowState {
  return typeof value === "string" && (CLOUD_WORKFLOW_STATES as readonly string[]).includes(value);
}

async function errorFromResponse(res: Response): Promise<CloudWorkflowApiError> {
  let message = `${res.status} ${res.statusText}`;
  let code: string | null = null;
  try {
    const body = stripSecretFields(
      (await res.json()) as { error?: { code?: string; message?: string } },
    );
    if (body.error?.message) message = body.error.message;
    if (body.error?.code) code = body.error.code;
  } catch {
    // Non-JSON / empty body — keep the status-line fallback.
  }
  return new CloudWorkflowApiError(message, res.status, code);
}

async function readJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await errorFromResponse(res);
  return stripSecretFields((await res.json()) as T);
}

function capabilitiesFromWire(raw: unknown): CloudCapabilities | null {
  if (!isRecord(raw)) return null;
  const read = (key: keyof CloudCapabilities): boolean => asBoolean(raw[key]) === true;
  return {
    private_github: read("private_github"),
    polling: read("polling"),
    streaming: read("streaming"),
    cancel: read("cancel"),
    patch: read("patch"),
    branch: read("branch"),
    pull_request: read("pull_request"),
    artifacts: read("artifacts"),
    logs: read("logs"),
  };
}

export function providerStatusFromWire(raw: unknown): CloudProviderStatus {
  const safe = stripSecretFields(isRecord(raw) ? raw : {});
  return {
    provider: asString(safe.provider) ?? "",
    configured: asBoolean(safe.configured) === true,
    status:
      asString(safe.status) ?? (asBoolean(safe.configured) === true ? "ready" : "not_configured"),
    workflow: asString(safe.workflow) ?? "",
    capabilities: capabilitiesFromWire(safe.capabilities),
  };
}

export function taskFromWire(raw: unknown): CloudTask {
  const safe = stripSecretFields(isRecord(raw) ? raw : {});
  const state = isCloudState(safe.state) ? safe.state : "failed";
  return {
    id: asString(safe.id) ?? "",
    object: "cloud.task",
    project_id: asString(safe.project_id) ?? "",
    provider: asString(safe.provider) ?? "",
    source_id: asString(safe.source_id) ?? "",
    starting_branch: asString(safe.starting_branch) ?? "",
    base_sha: asString(safe.base_sha),
    state,
    provider_task_id: asString(safe.provider_task_id),
    web_url: safeProviderWebUrl(asString(safe.web_url)),
    error_code: asString(safe.error_code),
    error: asString(safe.error),
    created_at: asNumber(safe.created_at) ?? 0,
    updated_at: asNumber(safe.updated_at),
    terminal_at: asNumber(safe.terminal_at),
  };
}

function artifactFromWire(raw: unknown): CloudArtifact {
  const safe = stripSecretFields(isRecord(raw) ? raw : {});
  return {
    id: asString(safe.id) ?? "",
    object: "cloud.artifact",
    kind: asString(safe.kind) ?? "",
    media_type: asString(safe.media_type) ?? "text/plain",
    base_commit: asString(safe.base_commit),
    checksum: asString(safe.checksum) ?? "",
    byte_size: asNumber(safe.byte_size) ?? 0,
    created_at: asNumber(safe.created_at) ?? 0,
  };
}

function eventFromWire(raw: unknown): CloudEvent {
  const safe = stripSecretFields(isRecord(raw) ? raw : {});
  const artifacts = Array.isArray(safe.artifacts) ? safe.artifacts.map(artifactFromWire) : [];
  return {
    id: asString(safe.id) ?? "",
    object: "cloud.event",
    provider_event_id: asString(safe.provider_event_id) ?? "",
    occurred_at: asNumber(safe.occurred_at) ?? 0,
    originator: asString(safe.originator) ?? "",
    description: asString(safe.description) ?? "",
    artifacts,
  };
}

export function artifactPreviewFromWire(raw: unknown): CloudArtifactPreview {
  const artifact = artifactFromWire(raw);
  const safe = stripSecretFields(isRecord(raw) ? raw : {});
  return {
    ...artifact,
    content: asString(safe.content) ?? "",
    truncated: asBoolean(safe.truncated) === true,
  };
}

/** GET /v1/cloud/providers/{provider_name} */
export async function getCloudProviderStatus(
  providerName: string = CLOUD_PROVIDER_JULES,
): Promise<CloudProviderStatus> {
  const res = await authenticatedFetch(`/v1/cloud/providers/${encodeURIComponent(providerName)}`);
  return providerStatusFromWire(await readJsonOrThrow<unknown>(res));
}

/** GET /v1/projects/{project_id}/cloud/tasks */
export async function listCloudTasks(projectId: string): Promise<CloudTask[]> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks`);
  const body = await readJsonOrThrow<CloudTaskList>(res);
  return (body.data ?? []).map(taskFromWire);
}

/**
 * POST /v1/projects/{project_id}/cloud/tasks
 *
 * `output_mode` is deliberately left off the body: the server derives the mode
 * from the provider's capabilities, and naming a mode the provider cannot
 * deliver is refused with `cloud_output_mode_unsupported` rather than
 * silently reinterpreted.
 */
export async function createCloudTask(
  projectId: string,
  input: Omit<CreateCloudWorkflowRequest, "provider" | "output_mode"> & {
    provider?: CloudProviderName;
  },
): Promise<CloudTask> {
  const body: CreateCloudWorkflowRequest = {
    provider: input.provider ?? CLOUD_PROVIDER_JULES,
    source_id: input.source_id,
    starting_branch: input.starting_branch,
    prompt: input.prompt,
  };
  if (input.title) body.title = input.title;
  if (input.base_sha) body.base_sha = input.base_sha;
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks`,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return taskFromWire(await readJsonOrThrow<unknown>(res));
}

/** GET /v1/projects/{project_id}/cloud/tasks/{task_id} */
export async function getCloudTask(projectId: string, taskId: string): Promise<CloudTask> {
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks/${encodeURIComponent(taskId)}`,
  );
  return taskFromWire(await readJsonOrThrow<unknown>(res));
}

/** GET /v1/projects/{project_id}/cloud/tasks/{task_id}/events */
export async function listCloudEvents(
  projectId: string,
  taskId: string,
  limit: number = CLOUD_EVENTS_DEFAULT_LIMIT,
): Promise<CloudEventList> {
  const bounded = Math.min(CLOUD_EVENTS_MAX_LIMIT, Math.max(1, limit));
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks/${encodeURIComponent(taskId)}/events?limit=${bounded}`,
  );
  const body = await readJsonOrThrow<CloudEventList>(res);
  return {
    object: "list",
    data: (body.data ?? []).map(eventFromWire),
    has_more: body.has_more === true,
  };
}

/** GET .../artifacts/{artifact_id}/preview — content is truncated to `limit`. */
export async function previewCloudArtifact(
  projectId: string,
  taskId: string,
  artifactId: string,
  limit: number = CLOUD_ARTIFACT_PREVIEW_DEFAULT_LIMIT,
): Promise<CloudArtifactPreview> {
  const bounded = Math.min(CLOUD_ARTIFACT_PREVIEW_MAX_LIMIT, Math.max(1, limit));
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifactId)}/preview?limit=${bounded}`,
  );
  return artifactPreviewFromWire(await readJsonOrThrow<unknown>(res));
}

export function cloudArtifactDownloadPath(
  projectId: string,
  taskId: string,
  artifactId: string,
): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/cloud/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifactId)}/download`;
}

const WINDOWS_RESERVED_DEVICE = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)/i;

/** Only `https:` URLs without credentials. `http:`, `javascript:`, and relative values are dropped. */
export function safeProviderWebUrl(raw: string | null | undefined): string | null {
  if (!raw || !raw.trim()) return null;
  try {
    const url = new URL(raw);
    if (url.protocol !== "https:") return null;
    if (url.username || url.password) return null;
    return url.toString();
  } catch {
    return null;
  }
}

/** Parse Content-Length when present. Invalid values throw; absence returns null. */
export function parseContentLength(header: string | null): number | null {
  if (header == null || header.trim() === "") return null;
  const trimmed = header.trim();
  if (!/^\d+$/.test(trimmed)) {
    throw new CloudWorkflowApiError(
      "Artifact Content-Length is invalid, so Studio refused the download.",
      0,
      null,
    );
  }
  const value = Number(trimmed);
  if (!Number.isSafeInteger(value)) {
    throw new CloudWorkflowApiError(
      "Artifact Content-Length is invalid, so Studio refused the download.",
      0,
      null,
    );
  }
  return value;
}

export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const star = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)/i.exec(header);
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1].trim().replace(/^"(.*)"$/, "$1"));
    } catch {
      // Fall through to the basic filename= parameter.
    }
  }
  const quoted = /filename\s*=\s*"((?:\\.|[^"\\])*)"/i.exec(header);
  if (quoted?.[1] != null) return quoted[1].replace(/\\(.)/g, "$1");
  const unquoted = /filename\s*=\s*([^;]+)/i.exec(header);
  if (unquoted?.[1]) return unquoted[1].trim();
  return null;
}

function sanitizeFilenameCandidate(raw: string): string | null {
  let name = raw.replace(/\\/g, "/");
  const slash = name.lastIndexOf("/");
  if (slash >= 0) name = name.slice(slash + 1);
  let cleaned = "";
  for (const char of name) {
    const code = char.charCodeAt(0);
    if (code < 32 || code === 127) continue;
    if ('<>:"|?*'.includes(char)) continue;
    cleaned += char;
  }
  cleaned = cleaned.trim().replace(/[. ]+$/g, "");
  if (!cleaned || cleaned === "." || cleaned === ".." || WINDOWS_RESERVED_DEVICE.test(cleaned)) {
    return null;
  }
  if (cleaned.length > CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH) {
    const extMatch = /\.[A-Za-z0-9]{1,8}$/.exec(cleaned);
    const ext = extMatch?.[0] ?? "";
    const budget = CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH - ext.length;
    cleaned = `${cleaned.slice(0, Math.max(1, budget))}${ext}`.slice(
      0,
      CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH,
    );
  }
  return cleaned;
}

/** Strip path separators, control chars, reserved device names, and over-long names. */
export function sanitizeDownloadFilename(raw: string | null | undefined, fallback: string): string {
  const cleaned = sanitizeFilenameCandidate(raw ?? "");
  if (cleaned) return cleaned;
  return sanitizeFilenameCandidate(fallback) ?? "cloud-artifact.patch";
}

/**
 * Read a download body with a hard byte cap. Validates Content-Length when
 * present, never calls `response.blob()`, and rejects unknown-length streams.
 */
export async function readBoundedResponseBytes(
  res: Response,
  maxBytes: number,
): Promise<Uint8Array> {
  const declared = parseContentLength(res.headers.get("content-length"));
  if (declared == null) {
    throw new CloudWorkflowApiError(
      "Artifact download is missing a trusted Content-Length, so Studio refused the unknown-length stream.",
      res.status,
      null,
    );
  }
  if (declared > maxBytes) {
    throw new CloudWorkflowApiError(
      `Artifact Content-Length is ${declared} bytes, which exceeds the ${maxBytes}-byte download limit.`,
      res.status,
      null,
    );
  }

  const body = res.body;
  if (!body) {
    if (declared === 0) return new Uint8Array();
    throw new CloudWorkflowApiError(
      "Artifact download is missing a readable body, so Studio refused the stream.",
      res.status,
      null,
    );
  }

  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    // Sequential pull is required: each read advances the same stream.
    /* oxlint-disable no-await-in-loop */
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || value.byteLength === 0) continue;
      total += value.byteLength;
      if (total > declared || total > maxBytes) {
        await reader.cancel();
        throw new CloudWorkflowApiError(
          `Artifact download exceeded the ${maxBytes}-byte limit.`,
          res.status,
          null,
        );
      }
      chunks.push(value);
    }
    /* oxlint-enable no-await-in-loop */
  } finally {
    reader.releaseLock();
  }

  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

/**
 * Download a patch artifact through the authenticated API. Never navigates
 * the document to the raw URL (cookies/headers would leak into a new context
 * and HTML media types must not render). The body is streamed with a byte cap
 * matching the backend patch maximum; `response.blob()` is never used.
 */
export async function downloadCloudArtifact(
  projectId: string,
  taskId: string,
  artifactId: string,
): Promise<void> {
  const res = await authenticatedFetch(cloudArtifactDownloadPath(projectId, taskId, artifactId));
  if (!res.ok) throw await errorFromResponse(res);
  const bytes = await readBoundedResponseBytes(res, CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES);
  const payload = new ArrayBuffer(bytes.byteLength);
  new Uint8Array(payload).set(bytes);
  const blob = new Blob([payload]);
  const filename = sanitizeDownloadFilename(
    parseContentDispositionFilename(res.headers.get("content-disposition")),
    `cloud-artifact-${artifactId}.patch`,
  );
  const objectUrl = URL.createObjectURL(blob);
  try {
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.rel = "noopener";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}
