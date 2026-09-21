import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { AdaptiveDeliveryPanel, DeliveryProposalPanel } from "./AdaptiveDeliveryPanel";

afterEach(cleanup);

it("shows proposed changes separately with an explicit rejection control", () => {
  render(
    <DeliveryProposalPanel
      proposal={{
        request_digest: "proposal",
        outcome: "Уточнить scope",
        contract_version: 2,
        changes: [{ node_id: "calc", before: { priority: 0 }, after: { priority: 5 } }],
      }}
      sessionId="root"
      revision={2}
      onRefresh={() => {}}
    />,
  );
  expect(screen.getByText("Изменения ещё не применены к задачам.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Отклонить предложение" })).toBeInTheDocument();
  expect(screen.getByText("calc: до → после")).toBeInTheDocument();
});

const graph = {
  version: 2 as const,
  graph_version: 1,
  paused: false,
  contract: {
    version: 1,
    outcome: "Работающий калькулятор",
    integration_owner: "writer",
    first_milestone: "run",
    quality_floor: [{ id: "e2e", criterion: "Сложение работает", minimum: 1 }],
    milestones: [{ id: "run", outcome: "Запустить калькулятор" }],
  },
  nodes: { calc: { id: "calc", member_id: "writer", task_id: "task", state: "review_passed" } },
  integration_queue: [],
  accepted_milestones: [],
  forecast: { range_s: [10, 50], confidence: 0.5, critical_path: ["calc"], basis: "predicted" },
};

it("shows candidates separately from accepted progress and discloses predictions", () => {
  render(<AdaptiveDeliveryPanel graph={graph} />);
  expect(screen.getByText("Принято: 0 / 1")).toBeInTheDocument();
  expect(screen.getByText("Review пройден")).toBeInTheDocument();
  expect(screen.getByText(/10–50 с/)).toBeInTheDocument();
  expect(screen.getByText(/Недостаточно данных/)).toBeInTheDocument();
  expect(screen.getByText(/Критический путь/)).toBeInTheDocument();
});

it("only reports measured accepted time when server acceptance exists", () => {
  render(
    <AdaptiveDeliveryPanel
      graph={{
        ...graph,
        accepted_milestones: ["run"],
        time_to_accepted_s: 34,
        accepted_digest: "abc",
      }}
    />,
  );
  expect(screen.getByText("Принято: 1 / 1")).toBeInTheDocument();
  expect(screen.getByText(/Время до принятого результата: 34 с/)).toBeInTheDocument();
});

it("retains attention state and blocker without inventing progress", () => {
  render(
    <AdaptiveDeliveryPanel
      graph={{ ...graph, paused: true, blocked_reason: "uncertain mutation" }}
    />,
  );
  expect(screen.getByText(/Приостановлено/)).toBeInTheDocument();
  expect(screen.getByText("uncertain mutation")).toBeInTheDocument();
});
