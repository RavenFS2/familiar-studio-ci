import { fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";
import { CreateCloudTaskForm } from "./CreateCloudTaskForm";
import {
  CLOUD_PROVIDER_JULES,
  CloudWorkflowApiError,
  type CloudProviderStatus,
} from "@/lib/cloudWorkflowsApi";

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

function renderForm(overrides: Partial<ComponentProps<typeof CreateCloudTaskForm>> = {}) {
  const onSubmit = vi.fn();
  render(
    <CreateCloudTaskForm
      open
      onOpenChange={vi.fn()}
      projectName="Cloud"
      provider={CLOUD_PROVIDER_JULES}
      onProviderChange={vi.fn()}
      providerStatus={ready}
      pending={false}
      error={null}
      onSubmit={onSubmit}
      {...overrides}
    />,
  );
  return { onSubmit };
}

describe("CreateCloudTaskForm", () => {
  it("shows the delivery the provider advertises, read-only", () => {
    renderForm();
    const output = screen.getByTestId("cloud-output-mode");
    expect(output).toHaveValue("patch");
    expect(output).toHaveAttribute("readonly");
    expect(screen.getByTestId("cloud-create-form")).toHaveTextContent(/patch only/i);
    expect(screen.getByTestId("cloud-create-form")).toHaveTextContent(
      /does not open, merge, or update a pull request/i,
    );
  });

  it("shows a pull-request delivery for a pull-request provider", () => {
    renderForm({
      provider: "hoplite",
      providerStatus: {
        ...ready,
        provider: "hoplite",
        workflow: "pull_request_only",
        capabilities: { ...ready.capabilities!, patch: false, pull_request: true },
      },
    });
    expect(screen.getByTestId("cloud-output-mode")).toHaveValue("pull request");
    expect(screen.getByTestId("cloud-create-form")).toHaveTextContent(/Output is a pull request/i);
    expect(screen.getByTestId("cloud-create-form")).toHaveTextContent(/Hoplite source id/i);
  });

  it("does not submit until source, branch, and prompt are present", () => {
    const { onSubmit } = renderForm();
    fireEvent.click(screen.getByTestId("cloud-create-submit"));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByTestId("cloud-create-error")).toHaveTextContent(/source id is required/i);
  });

  it("submits the selected provider and no output mode", () => {
    const { onSubmit } = renderForm();
    fireEvent.change(screen.getByTestId("cloud-source-id"), {
      target: { value: "sources/github/acme/repo" },
    });
    fireEvent.change(screen.getByTestId("cloud-starting-branch"), { target: { value: "main" } });
    fireEvent.change(screen.getByTestId("cloud-prompt"), { target: { value: "Fix the test" } });
    fireEvent.click(screen.getByTestId("cloud-create-submit"));
    expect(onSubmit).toHaveBeenCalledWith({
      provider: CLOUD_PROVIDER_JULES,
      source_id: "sources/github/acme/repo",
      starting_branch: "main",
      prompt: "Fix the test",
      title: null,
      base_sha: null,
    });
  });

  it("surfaces quota errors from the API", () => {
    renderForm({
      error: new CloudWorkflowApiError("quota", 429, "cloud_quota_refused"),
    });
    expect(screen.getByTestId("cloud-create-error")).toHaveTextContent(/quota/i);
  });

  it("surfaces auth-refused and ambiguous create codes", () => {
    const { rerender } = render(
      <CreateCloudTaskForm
        open
        onOpenChange={vi.fn()}
        projectName="Cloud"
        provider={CLOUD_PROVIDER_JULES}
        onProviderChange={vi.fn()}
        providerStatus={ready}
        pending={false}
        error={new CloudWorkflowApiError("auth", 403, "cloud_auth_refused")}
        onSubmit={vi.fn()}
      />,
    );
    expect(screen.getByTestId("cloud-create-error")).toHaveTextContent(/authentication or access/i);
    rerender(
      <CreateCloudTaskForm
        open
        onOpenChange={vi.fn()}
        projectName="Cloud"
        provider={CLOUD_PROVIDER_JULES}
        onProviderChange={vi.fn()}
        providerStatus={ready}
        pending={false}
        error={new CloudWorkflowApiError("amb", 409, "cloud_create_ambiguous")}
        onSubmit={vi.fn()}
      />,
    );
    expect(screen.getByTestId("cloud-create-error")).toHaveTextContent(/did not retry/i);
  });

  it("disables submit when Jules is not configured", () => {
    renderForm({
      providerStatus: { ...ready, configured: false, status: "not_configured", capabilities: null },
    });
    expect(screen.getByTestId("cloud-create-submit")).toBeDisabled();
  });
});
