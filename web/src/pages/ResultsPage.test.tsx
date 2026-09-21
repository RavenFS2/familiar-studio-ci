import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ResultsPage } from "./ResultsPage";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => fetch(...(args as [RequestInfo, RequestInit])),
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const task = {
  attempts: 1,
  id: "t1",
  goal: "Рабочий экспорт",
  state: "succeeded",
  conversation_id: "c1",
  terminal_reason: "recovered_by_artifact_observation",
  created_at: 100,
  closed_at: 120,
  acceptance: { kind: "artifact", spec: { path: "result.txt" } },
};

it("shows actual evidence, recovery reason and conversation without mutations", async () => {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      expect(init?.method ?? "GET").toBe("GET");
      requests.push(url);
      const body = url.includes("metrics")
        ? {
            declared: 1,
            closed: 1,
            verified_successes: 1,
            asserted_successes: 0,
            stalled_open: 27,
            attention_required: 54,
          }
        : url.includes("acceptance-checks")
          ? {
              data: [
                {
                  id: "ck1",
                  attempt: 1,
                  outcome: "passed",
                  provenance: "platform_observed",
                  detail: { sha256: "abc123", path: "result.txt" },
                  evidence: "result.txt",
                },
              ],
            }
          : url.includes("recovery")
            ? { data: [] }
            : { data: [task] };
      return new Response(JSON.stringify(body));
    }),
  );
  render(
    <MemoryRouter>
      <ResultsPage />
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Рабочий экспорт/ }));
  expect(await screen.findByText("abc123")).toBeInTheDocument();
  expect(screen.getByText("Требуют внимания — за всё время").nextElementSibling).toHaveTextContent(
    "54",
  );
  expect(
    screen.getByText("Без движения более 6 часов — за всё время").nextElementSibling,
  ).toHaveTextContent("27");
  expect(screen.getByText("Объявлено за 7 дней").nextElementSibling).toHaveTextContent("1");
  expect(screen.getByText("Подтверждено платформой")).toBeInTheDocument();
  expect(screen.getByText("Восстановлено проверкой артефакта")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Открыть разговор" })).toHaveAttribute("href", "/c/c1");
  expect(requests.some((x) => x.includes("recovery?task_id=t1"))).toBe(true);
});

it("does not describe an agent assertion as verified", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(
            url.includes("metrics")
              ? {}
              : url.includes("acceptance-checks")
                ? {
                    data: [
                      {
                        id: "c",
                        attempt: 1,
                        outcome: "passed",
                        provenance: "agent_reported",
                        detail: {},
                      },
                    ],
                  }
                : url.includes("recovery")
                  ? { data: [] }
                  : { data: [task] },
          ),
        ),
    ),
  );
  render(
    <MemoryRouter>
      <ResultsPage />
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Рабочий экспорт/ }));
  expect(
    await screen.findByText("По отчёту агента — без независимого подтверждения"),
  ).toBeInTheDocument();
  expect(screen.queryByText("Подтверждено платформой")).not.toBeInTheDocument();
});

it("shows API failure with retry", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("", { status: 503 })),
  );
  render(
    <MemoryRouter>
      <ResultsPage />
    </MemoryRouter>,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить результаты");
  expect(screen.getByRole("button", { name: "Повторить" })).toBeInTheDocument();
});

it("shows empty state", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ data: [] }))),
  );
  render(
    <MemoryRouter>
      <ResultsPage />
    </MemoryRouter>,
  );
  expect(await screen.findByText("Задач пока нет")).toBeInTheDocument();
});

it("does not reuse a previous attempt as proof of the current result", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url: string) =>
        new Response(
          JSON.stringify(
            url.includes("metrics")
              ? {}
              : url.includes("acceptance-checks")
                ? {
                    data: [
                      {
                        id: "old",
                        attempt: 0,
                        outcome: "passed",
                        provenance: "platform_observed",
                        detail: {},
                      },
                    ],
                  }
                : url.includes("recovery")
                  ? { data: [] }
                  : { data: [task] },
          ),
        ),
    ),
  );
  render(
    <MemoryRouter>
      <ResultsPage />
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole("button", { name: /Рабочий экспорт/ }));
  expect(await screen.findByText("Проверка относится к прошлой попытке")).toBeInTheDocument();
  expect(screen.queryByText("Подтверждено платформой")).not.toBeInTheDocument();
});
