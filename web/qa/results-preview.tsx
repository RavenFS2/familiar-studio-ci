// Isolated visual fixture. No calls to an installed backend or model provider.
import React from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { ResultsPage } from "../src/pages/ResultsPage";
import "../src/index.css";

const task = {
  id: "preview-task",
  goal: "Экспорт отчёта по проекту",
  state: "succeeded",
  attempts: 1,
  conversation_id: "preview-session",
  terminal_reason: "recovered_by_artifact_observation",
  created_at: 100,
  closed_at: 124,
  acceptance: { kind: "artifact", spec: { path: "output/report.csv" } },
};
window.fetch = async (input, init) => {
  if (init?.method && init.method !== "GET") throw new Error("Preview is read-only");
  const url = String(input);
  const body = url.includes("/metrics")
    ? { declared: 8, verified_successes: 4, asserted_successes: 1, stalled_open: 2 }
    : url.includes("/acceptance-checks")
      ? {
          data: [
            {
              id: "preview-check",
              attempt: 1,
              outcome: "passed",
              provenance: "platform_observed",
              evidence: "output/report.csv",
              detail: {
                sha256: "a1b2c3d4e5f67890a1b2c3d4e5f67890a1b2c3d4e5f67890a1b2c3d4e5f67890",
              },
            },
          ],
        }
      : url.includes("/recovery")
        ? { data: [] }
        : {
            data: [
              task,
              {
                ...task,
                id: "waiting",
                goal: "Проверка импорта данных",
                state: "ready",
                closed_at: null,
              },
            ],
          };
  return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
};
createRoot(document.getElementById("root")!).render(
  <MemoryRouter>
    <ResultsPage />
  </MemoryRouter>,
);
