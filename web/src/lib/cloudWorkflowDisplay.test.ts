import { describe, expect, it } from "vitest";
import {
  CANCEL_UNSUPPORTED_COPY,
  CLOUD_GENERIC_ERROR_COPY,
  NO_AUTO_PR_COPY,
  PATCH_ONLY_COPY,
  cancelIsSupported,
  cloudErrorCopy,
  cloudLifecycleStatus,
  cloudQueryErrorCopy,
  cloudStateLabel,
  cloudTaskErrorCopy,
  isCloudPathname,
  isForkCloudState,
  isProviderReady,
  isTerminalCloudState,
  providerReadinessMessage,
  pullRequestIsSupported,
} from "./cloudWorkflowDisplay";
import { CloudWorkflowApiError, type CloudProviderStatus } from "./cloudWorkflowsApi";

const ready: CloudProviderStatus = {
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

describe("cloud lifecycle", () => {
  it("treats create_ambiguous, failed, and completed as terminal", () => {
    expect(isTerminalCloudState("create_ambiguous")).toBe(true);
    expect(isTerminalCloudState("failed")).toBe(true);
    expect(isTerminalCloudState("completed")).toBe(true);
    expect(isTerminalCloudState("running")).toBe(false);
    expect(isTerminalCloudState("creating")).toBe(false);
  });

  it("labels states without inventing progress percentages", () => {
    expect(cloudStateLabel("awaiting_approval")).toBe("Awaiting approval");
    expect(cloudStateLabel("create_ambiguous")).toBe("Create outcome unknown");
    expect(cloudLifecycleStatus("running", "running")).toBe("current");
    expect(cloudLifecycleStatus("running", "queued")).toBe("done");
    expect(cloudLifecycleStatus("running", "completed")).toBe("upcoming");
    expect(cloudLifecycleStatus("failed", "running")).toBe("upcoming");
    expect(isForkCloudState("create_ambiguous")).toBe(true);
  });
});

describe("error and capability copy", () => {
  it("maps quota, auth, and ambiguous codes to honest messages", () => {
    expect(cloudErrorCopy("cloud_quota_refused")).toMatch(/quota/i);
    expect(cloudErrorCopy("cloud_auth_refused")).toMatch(/refused/i);
    expect(cloudErrorCopy("cloud_create_ambiguous")).toMatch(/did not retry/i);
    expect(cloudErrorCopy("cloud_concurrency_limit")).toMatch(
      /one active task per cloud provider/i,
    );
  });

  it("uses generic copy for unknown or absent durable task codes", () => {
    const leaked = "Bearer tok_live_jules leaked from provider internals";
    expect(cloudTaskErrorCopy("not_a_real_code")).toBe(CLOUD_GENERIC_ERROR_COPY);
    expect(cloudTaskErrorCopy(null)).toBe(CLOUD_GENERIC_ERROR_COPY);
    expect(cloudTaskErrorCopy(undefined)).toBe(CLOUD_GENERIC_ERROR_COPY);
    expect(cloudTaskErrorCopy("cloud_quota_refused")).toMatch(/quota/i);
    expect(cloudTaskErrorCopy("not_a_real_code")).not.toContain(leaked);
  });

  it("describes patch-only, no-auto-PR, and unsupported cancel", () => {
    expect(PATCH_ONLY_COPY).toMatch(/patch only/i);
    expect(NO_AUTO_PR_COPY).toMatch(/will not create a pull request/i);
    expect(CANCEL_UNSUPPORTED_COPY).toMatch(/cannot cancel/i);
    expect(cancelIsSupported(ready.capabilities)).toBe(false);
    expect(pullRequestIsSupported(ready.capabilities)).toBe(false);
  });

  it("treats an unconfigured provider as not ready", () => {
    expect(isProviderReady({ ...ready, configured: false, status: "not_configured" })).toBe(false);
    expect(
      providerReadinessMessage({ ...ready, configured: false, status: "not_configured" }),
    ).toMatch(/not configured/i);
    expect(isProviderReady(ready)).toBe(true);
  });

  it("requires the advertised delivery to match a capability the provider reports", () => {
    expect(isProviderReady({ ...ready, workflow: "pull_request" })).toBe(false);
    expect(
      isProviderReady({
        ...ready,
        capabilities: { ...ready.capabilities!, patch: false },
      }),
    ).toBe(false);
    expect(isProviderReady({ ...ready, capabilities: null })).toBe(false);
    expect(providerReadinessMessage({ ...ready, workflow: "pull_request" })).toMatch(
      /does not advertise a delivery/i,
    );
    // A pull-request provider is ready on its own terms, not on Jules'.
    const hoplite: CloudProviderStatus = {
      ...ready,
      provider: "hoplite",
      workflow: "pull_request_only",
      capabilities: { ...ready.capabilities!, patch: false, pull_request: true },
    };
    expect(isProviderReady(hoplite)).toBe(true);
    expect(providerReadinessMessage(hoplite)).toMatch(/Hoplite is configured/i);
    expect(providerReadinessMessage(hoplite)).toMatch(/pull-request workflow/i);
    expect(isProviderReady({ ...hoplite, workflow: "patch_only" })).toBe(false);
  });
});

describe("cloudQueryErrorCopy", () => {
  it("maps typed API errors including unauthorized", () => {
    expect(
      cloudQueryErrorCopy(new CloudWorkflowApiError("nope", 401, "unauthorized"), "fallback"),
    ).toMatch(/sign in/i);
    expect(cloudQueryErrorCopy(new Error("plain"), "fallback")).toBe("plain");
    expect(cloudQueryErrorCopy(null, "fallback")).toBe("fallback");
  });
});

describe("isCloudPathname", () => {
  it("matches list and detail cloud routes, including an embed prefix", () => {
    expect(isCloudPathname("/cloud")).toBe(true);
    expect(isCloudPathname("/cloud/proj_1/task_1")).toBe(true);
    expect(isCloudPathname("/ml/omnigent-embed/cloud")).toBe(true);
    expect(isCloudPathname("/tasks")).toBe(false);
    expect(isCloudPathname("/")).toBe(false);
  });
});
