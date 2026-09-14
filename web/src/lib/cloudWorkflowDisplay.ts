/**
 * Presentation helpers for cloud workflow UI. Lifecycle labels, error copy,
 * and capability notices stay honest: they only describe states and codes the
 * API actually returns. Cancel and pull-request actions are never invented.
 */

import {
  CLOUD_PROVIDER_HOPLITE,
  CLOUD_PROVIDER_JULES,
  CLOUD_TERMINAL_STATES,
  CloudWorkflowApiError,
  type CloudCapabilities,
  type CloudProviderStatus,
  type CloudTask,
  type CloudWorkflowState,
} from "./cloudWorkflowsApi";

const PROVIDER_LABELS: Record<string, string> = {
  [CLOUD_PROVIDER_JULES]: "Jules",
  [CLOUD_PROVIDER_HOPLITE]: "Hoplite",
};

/** Human-facing provider name, falling back to the wire name. */
export function cloudProviderLabel(provider: string): string {
  return PROVIDER_LABELS[provider] ?? provider;
}

export function isTerminalCloudState(state: CloudWorkflowState): boolean {
  return CLOUD_TERMINAL_STATES.has(state);
}

export function cloudStateLabel(state: CloudWorkflowState): string {
  switch (state) {
    case "creating":
      return "Creating";
    case "create_ambiguous":
      return "Create outcome unknown";
    case "queued":
      return "Queued";
    case "planning":
      return "Planning";
    case "awaiting_approval":
      return "Awaiting approval";
    case "awaiting_input":
      return "Awaiting input";
    case "running":
      return "Running";
    case "paused":
      return "Paused";
    case "failed":
      return "Failed";
    case "completed":
      return "Completed";
  }
}

/** Ordered lifecycle the UI may illustrate. Terminal forks are not a "next step". */
export const CLOUD_LIFECYCLE_STEPS: readonly CloudWorkflowState[] = [
  "creating",
  "queued",
  "planning",
  "awaiting_approval",
  "awaiting_input",
  "running",
  "completed",
];

export function cloudLifecycleStepIndex(state: CloudWorkflowState): number {
  if (state === "paused") return CLOUD_LIFECYCLE_STEPS.indexOf("running");
  if (state === "failed" || state === "create_ambiguous") {
    return CLOUD_LIFECYCLE_STEPS.indexOf("creating");
  }
  const index = CLOUD_LIFECYCLE_STEPS.indexOf(state);
  return index >= 0 ? index : 0;
}

export function cloudTaskTitle(task: CloudTask): string {
  return task.id.slice(0, 8);
}

export const PATCH_ONLY_COPY =
  "Output is a patch only. Studio does not open, merge, or update a pull request.";

export const PULL_REQUEST_ONLY_COPY =
  "Output is a pull request. Studio does not merge it — you review and merge it yourself.";

export const NO_AUTO_PR_COPY =
  "This workflow will not create a pull request. Download the patch and apply it yourself.";

export const CANCEL_UNSUPPORTED_COPY =
  "Studio cannot cancel cloud tasks. There is no cancel action, and the provider reports cancel as unsupported.";

/** What this provider delivers, from the workflow the status endpoint advertises. */
export function cloudDeliveryCopy(status: CloudProviderStatus | undefined): string {
  return status?.workflow === "pull_request_only" ? PULL_REQUEST_ONLY_COPY : PATCH_ONLY_COPY;
}

export function sourceReadinessCopy(provider: string): string {
  const label = cloudProviderLabel(provider);
  const example =
    provider === CLOUD_PROVIDER_HOPLITE
      ? "sources/hoplite/<project id>/owner/repo"
      : "sources/github/owner/repo";
  return `Studio checks the source and starting branch against ${label} when you submit. Use the ${label} source id (for example ${example}) and a branch ${label} advertises for that source.`;
}

export const OWNER_PRIVATE_COPY = "Cloud tasks are private to you. Other members cannot see them.";

const ERROR_COPY: Record<string, string> = {
  unauthorized: "Sign in to use cloud workflows.",
  cloud_provider_not_configured:
    "This cloud provider is not configured on this server. An admin must set its API key first.",
  cloud_source_not_found: "The provider does not recognize that source id.",
  cloud_branch_not_found: "The provider does not advertise that starting branch for this source.",
  cloud_concurrency_limit: "Studio allows one active task per cloud provider at a time.",
  cloud_create_ambiguous:
    "The provider did not confirm whether the task was created. Studio kept a durable record and did not retry. Check the provider before creating another task.",
  cloud_auth_refused: "The provider refused authentication or access.",
  cloud_quota_refused: "The provider's quota refused this request. Wait and try again later.",
  cloud_provider_unavailable: "The provider is unavailable right now.",
  cloud_provider_error: "The provider rejected the request.",
  cloud_output_mode_unsupported:
    "This provider cannot deliver the requested output. Studio did not start the task.",
  not_found: "Cloud task not found.",
};

export const CLOUD_GENERIC_ERROR_COPY = "Cloud workflow request failed.";

export function cloudErrorCopy(code: string | null | undefined, fallback?: string | null): string {
  if (code && ERROR_COPY[code]) return ERROR_COPY[code];
  if (fallback && fallback.trim()) return fallback;
  return CLOUD_GENERIC_ERROR_COPY;
}

/** Durable task banner copy. Maps known error_code values only; never uses raw task.error. */
export function cloudTaskErrorCopy(errorCode: string | null | undefined): string {
  return cloudErrorCopy(errorCode);
}

export type CloudLifecycleStatus = "current" | "done" | "upcoming";

export function isForkCloudState(state: CloudWorkflowState): boolean {
  return state === "failed" || state === "create_ambiguous" || state === "paused";
}

/** Visual status of a canonical lifecycle chip. Forks (failed / ambiguous / paused) render separately. */
export function cloudLifecycleStatus(
  state: CloudWorkflowState,
  step: CloudWorkflowState,
): CloudLifecycleStatus {
  if (state === "failed" || state === "create_ambiguous") return "upcoming";
  if (state === "paused") {
    if (step === "running") return "current";
    const runningIndex = CLOUD_LIFECYCLE_STEPS.indexOf("running");
    const stepIndex = CLOUD_LIFECYCLE_STEPS.indexOf(step);
    return stepIndex >= 0 && stepIndex < runningIndex ? "done" : "upcoming";
  }
  const currentIndex = CLOUD_LIFECYCLE_STEPS.indexOf(state);
  const stepIndex = CLOUD_LIFECYCLE_STEPS.indexOf(step);
  if (stepIndex === currentIndex) return "current";
  if (stepIndex >= 0 && currentIndex >= 0 && stepIndex < currentIndex) return "done";
  return "upcoming";
}

export function cloudQueryErrorCopy(error: unknown, fallback: string): string {
  if (error instanceof CloudWorkflowApiError) {
    return cloudErrorCopy(error.code, error.message);
  }
  if (error instanceof Error && error.message.trim()) return error.message;
  return fallback;
}

export function isCloudPathname(pathname: string): boolean {
  return pathname.split("/").filter(Boolean).includes("cloud");
}

export function providerReadinessMessage(status: CloudProviderStatus): string {
  const label = cloudProviderLabel(status.provider);
  if (!status.configured || status.status !== "ready") {
    return cloudErrorCopy("cloud_provider_not_configured");
  }
  if (!isProviderReady(status)) {
    return `${label} is configured, but this server does not advertise a delivery Studio can run. Studio will not start a cloud task.`;
  }
  return status.workflow === "pull_request_only"
    ? `${label} is configured. Studio will run a pull-request workflow.`
    : `${label} is configured. Studio will run a patch-only workflow.`;
}

/**
 * A provider is usable when the delivery it advertises matches a capability it
 * actually reports: a patch-only workflow needs `patch`, a pull-request
 * workflow needs `pull_request`. Anything else Studio refuses to drive.
 */
export function isProviderReady(status: CloudProviderStatus | undefined): boolean {
  if (!status?.configured || status.status !== "ready") return false;
  if (status.workflow === "patch_only") return status.capabilities?.patch === true;
  if (status.workflow === "pull_request_only") return status.capabilities?.pull_request === true;
  return false;
}

export function cancelIsSupported(capabilities: CloudCapabilities | null | undefined): boolean {
  return capabilities?.cancel === true;
}

export function pullRequestIsSupported(
  capabilities: CloudCapabilities | null | undefined,
): boolean {
  return capabilities?.pull_request === true;
}

export function patchIsSupported(capabilities: CloudCapabilities | null | undefined): boolean {
  return capabilities?.patch === true;
}

/** Epoch-seconds → ms for relativeTime. */
export function cloudTimestampMs(epochSeconds: number | null | undefined): number | null {
  if (epochSeconds == null || !Number.isFinite(epochSeconds) || epochSeconds <= 0) return null;
  return epochSeconds * 1000;
}
