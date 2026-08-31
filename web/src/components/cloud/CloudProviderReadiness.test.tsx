import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CloudProviderReadiness } from "./CloudProviderReadiness";
import type { CloudProviderStatus } from "@/lib/cloudWorkflowsApi";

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

describe("CloudProviderReadiness", () => {
  it("shows patch-only, no-auto-PR, and unsupported cancel when Jules is ready", () => {
    render(<CloudProviderReadiness status={ready} isLoading={false} isError={false} />);
    const region = screen.getByTestId("cloud-provider-readiness");
    expect(region).toHaveAttribute("data-ready", "true");
    expect(region).toHaveTextContent(/patch only/i);
    expect(region).toHaveTextContent(/will not create a pull request/i);
    expect(region).toHaveTextContent(/cannot cancel/i);
    expect(region).toHaveTextContent(/cancel no/i);
    expect(region.textContent?.toLowerCase()).not.toContain("secret");
  });

  it("explains when Jules is not configured", () => {
    render(
      <CloudProviderReadiness
        status={{ ...ready, configured: false, status: "not_configured", capabilities: null }}
        isLoading={false}
        isError={false}
      />,
    );
    expect(screen.getByTestId("cloud-provider-readiness")).toHaveAttribute("data-ready", "false");
    expect(screen.getByText(/not configured/i)).toBeInTheDocument();
  });

  it("is not ready when workflow is not patch_only or patch is unsupported", () => {
    render(
      <CloudProviderReadiness
        status={{ ...ready, workflow: "pull_request" }}
        isLoading={false}
        isError={false}
      />,
    );
    expect(screen.getByTestId("cloud-provider-readiness")).toHaveAttribute("data-ready", "false");
    expect(screen.getByText(/patch-only workflow/i)).toBeInTheDocument();
  });
});
