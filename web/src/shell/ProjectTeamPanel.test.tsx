import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { RoutingProvider, basenamedRouting } from "@/lib/routing";
import { ProjectTeamPanel } from "./ProjectTeamPanel";
import { projectTeamFixture } from "./ProjectTeamPanel.fixture";

afterEach(cleanup);

function show(overrides = {}) {
  return render(
    <ProjectTeamPanel defaultExpanded state={{ ...projectTeamFixture, ...overrides }} />,
    { wrapper: MemoryRouter },
  );
}

describe("ProjectTeamPanel", () => {
  it("does not add a panel to an ordinary chat", () => {
    expect(render(<ProjectTeamPanel state={null} />).container.firstChild).toBeNull();
  });

  it("shows the chat protocol, council and configured routes without claiming model verification", () => {
    show();
    expect(screen.getByText("Команда проекта")).toBeInTheDocument();
    expect(screen.getByText("Решение принято")).toBeInTheDocument();
    expect(screen.getByText("Сделать небольшой таймер")).toBeInTheDocument();
    expect(screen.getByText("Выбрано: openai · gpt-5.6-sol")).toBeInTheDocument();
    expect(screen.getByText(/Подготовка и изменения остаются в чате/)).toBeInTheDocument();
  });

  it("renders supervisor edges and uses actual runtime status, never a reservation as proof of work", () => {
    show();
    const manager = screen.getByTestId("team-member-manager");
    expect(within(manager).getByText("Ожидает")).toBeInTheDocument();
    expect(screen.getByTestId("team-children-manager")).toContainElement(
      screen.getByTestId("team-member-ui"),
    );
    expect(within(screen.getByTestId("team-member-ui")).getByText("Ошибка")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("team-member-logic")).getByText("Не запускался"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("team-member-technical")).getByText("Статус неизвестен"),
    ).toBeInTheDocument();
  });

  it("does not call ready or idle completed and links to actual member sessions", () => {
    show();
    expect(screen.queryByText("Проект завершён")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Открыть чат UI" })).toHaveAttribute(
      "href",
      "/c/ui-session",
    );
    expect(screen.getByText("Свободен")).toBeInTheDocument();
  });

  it("honors filtered blind views without inventing missing proposals or memory counts", () => {
    show({
      phase: "blind",
      proposals: {},
      discussion: [],
      decision: null,
      members: projectTeamFixture.members.map((m) => ({ ...m, memory: [] })),
    });
    expect(screen.getByText("Независимые предложения")).toBeInTheDocument();
    expect(screen.queryByText("Сократим интерфейс до трёх кнопок")).not.toBeInTheDocument();
    expect(screen.queryByText(/Память ·/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/Предложение пока не доступно/)).toHaveLength(3);
  });

  it("exposes server-visible discussions, objections, memory and decision", () => {
    show();
    expect(screen.getByText("Сократим интерфейс до трёх кнопок")).toBeInTheDocument();
    expect(screen.getByText("Возражение: проверить клавиатуру")).toBeInTheDocument();
    expect(screen.getByText("Добавить проверку Tab")).toBeInTheDocument();
    expect(screen.getByText("Память · 1")).toBeInTheDocument();
  });

  it("keeps last state readable on refresh error and offers an explicit retry", () => {
    const retry = vi.fn();
    render(
      <ProjectTeamPanel
        defaultExpanded
        state={projectTeamFixture}
        error={new Error("offline")}
        onRetry={retry}
      />,
      { wrapper: MemoryRouter },
    );
    expect(screen.getByText(/Не удалось обновить/)).toBeInTheDocument();
    expect(screen.getByText("Команда проекта")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it("computes budget remaining from server time, not the browser clock", () => {
    show({ server_time: 1000, timing: { started_at: 900, deadline_at: 1120 } });
    expect(screen.getByText(/Осталось по серверу: 2 мин/)).toBeInTheDocument();
  });

  it("navigates within an embedded mount without reloading the document", () => {
    function Location() {
      return <output data-testid="location">{useLocation().pathname}</output>;
    }
    render(
      <MemoryRouter initialEntries={["/embedded/fs/c/root"]}>
        <RoutingProvider value={basenamedRouting("/embedded/fs")}>
          <ProjectTeamPanel defaultExpanded state={projectTeamFixture} />
          <Location />
        </RoutingProvider>
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", { name: "Открыть чат UI" });
    expect(link).toHaveAttribute("href", "/embedded/fs/c/ui-session");
    fireEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent("/embedded/fs/c/ui-session");
  });
});
