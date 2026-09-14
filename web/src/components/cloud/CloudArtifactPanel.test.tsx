import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CloudArtifactPanel } from "./CloudArtifactPanel";
import * as hooks from "@/hooks/useCloudWorkflows";
import * as api from "@/lib/cloudWorkflowsApi";
import type { CloudArtifact } from "@/lib/cloudWorkflowsApi";

vi.mock("@/hooks/useCloudWorkflows", () => ({
  useCloudArtifactPreview: vi.fn(),
}));

vi.mock("@/lib/cloudWorkflowsApi", async () => {
  const actual = await vi.importActual<typeof api>("@/lib/cloudWorkflowsApi");
  return { ...actual, downloadCloudArtifact: vi.fn() };
});

const artifact: CloudArtifact = {
  id: "art_1",
  object: "cloud.artifact",
  kind: "patch",
  media_type: "text/x-diff",
  base_commit: "deadbeef",
  checksum: "abc123def456",
  byte_size: 12,
  created_at: 101,
};

describe("CloudArtifactPanel", () => {
  beforeEach(() => {
    vi.mocked(hooks.useCloudArtifactPreview).mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudArtifactPreview>);
    vi.mocked(api.downloadCloudArtifact).mockResolvedValue(undefined);
  });

  it("shows metadata without secret values and loads a bounded text preview", () => {
    vi.mocked(hooks.useCloudArtifactPreview).mockReturnValue({
      data: { ...artifact, content: "diff --git a b", truncated: true },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof hooks.useCloudArtifactPreview>);
    render(<CloudArtifactPanel projectId="proj_1" taskId="task_1" artifact={artifact} />);
    expect(screen.getByTestId("cloud-artifact")).toHaveTextContent("patch");
    expect(screen.getByTestId("cloud-artifact")).toHaveTextContent("12 bytes");
    expect(screen.getByTestId("cloud-artifact").textContent?.toLowerCase()).not.toContain("secret");
    fireEvent.click(screen.getByTestId("cloud-artifact-preview-toggle"));
    expect(screen.getByTestId("cloud-artifact-preview")).toHaveTextContent("diff --git a b");
    expect(screen.getByTestId("cloud-preview-truncated")).toBeInTheDocument();
    expect(screen.queryByText(/<script/i)).toBeNull();
  });

  it("downloads through the authenticated helper", async () => {
    render(<CloudArtifactPanel projectId="proj_1" taskId="task_1" artifact={artifact} />);
    fireEvent.click(screen.getByTestId("cloud-artifact-download"));
    await waitFor(() =>
      expect(api.downloadCloudArtifact).toHaveBeenCalledWith("proj_1", "task_1", "art_1"),
    );
  });
});
