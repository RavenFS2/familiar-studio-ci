import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { CloudTaskRow } from "./CloudTaskRow";
import type { CloudTask } from "@/lib/cloudWorkflowsApi";

const task: CloudTask = {
  id: "task_1",
  object: "cloud.task",
  project_id: "proj_1",
  provider: "jules",
  source_id: "sources/github/acme/repo",
  starting_branch: "main",
  base_sha: null,
  state: "running",
  provider_task_id: "prov_1",
  web_url: null,
  error_code: null,
  error: null,
  created_at: 100,
  updated_at: 110,
  terminal_at: null,
};

describe("CloudTaskRow", () => {
  it("links to the project-bound detail route and shows the live state", () => {
    render(
      <MemoryRouter>
        <CloudTaskRow task={task} nowMs={110_000} />
      </MemoryRouter>,
    );
    const row = screen.getByTestId("cloud-task-row");
    expect(row).toHaveAttribute("href", "/cloud/proj_1/task_1");
    expect(row).toHaveTextContent("sources/github/acme/repo@main");
    expect(row).toHaveTextContent("Patch-only");
    expect(screen.getByTestId("cloud-task-state")).toHaveAttribute("data-state", "running");
    expect(row.textContent).not.toMatch(/pull request/i);
  });

  it("maps error_code copy and never renders raw task.error", () => {
    render(
      <MemoryRouter>
        <CloudTaskRow
          task={{
            ...task,
            state: "failed",
            error_code: "cloud_quota_refused",
            error: "internal Jules stacktrace leaked",
          }}
          nowMs={110_000}
        />
      </MemoryRouter>,
    );
    const row = screen.getByTestId("cloud-task-row");
    expect(row).toHaveTextContent(/quota/i);
    expect(row).not.toHaveTextContent("internal Jules stacktrace leaked");
  });

  it("omits unmapped raw error text from the list row", () => {
    render(
      <MemoryRouter>
        <CloudTaskRow
          task={{ ...task, error: "leaked provider internals", error_code: null }}
          nowMs={110_000}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("cloud-task-row")).not.toHaveTextContent("leaked provider internals");
  });
});
