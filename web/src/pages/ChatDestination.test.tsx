import { useEffect, useState } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { jarvisFixture } from "@/shell/JarvisPanel.fixture";
import { ChatDestination } from "./ChatDestination";

const state = vi.hoisted(() => ({
  data: null as unknown,
  error: null as Error | null,
  mounts: 0,
  refetch: vi.fn(),
}));
vi.mock("@/hooks/useJarvis", () => ({
  useJarvis: () => ({ ...state, isPending: !state.data && !state.error }),
}));
vi.mock("@/lib/embedded", () => ({ useIsEmbedded: () => false }));
vi.mock("@/shell/JarvisSidebarEntry", () => ({
  JarvisSidebarEntry: () => <button type="button">Открыть Джарвиса</button>,
}));
vi.mock("./ChatPage", () => ({
  ChatPage: () => {
    const [draft, setDraft] = useState("");
    const navigate = useNavigate();
    useEffect(() => {
      state.mounts++;
    }, []);
    return (
      <>
        <textarea aria-label="draft" value={draft} onChange={(e) => setDraft(e.target.value)} />
        <button type="button" onClick={() => navigate("/c/created")}>
          create
        </button>
      </>
    );
  },
}));

function Location() {
  const location = useLocation();
  return <output aria-label="location">{location.pathname + location.search}</output>;
}
function mount(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Location />
      <Routes>
        <Route path="/" element={<ChatDestination home />} />
        <Route path="/new" element={<ChatDestination />} />
        <Route path="/c/:conversationId" element={<ChatDestination />} />
      </Routes>
    </MemoryRouter>,
  );
}
beforeEach(() => {
  state.data = jarvisFixture;
  state.error = null;
  state.mounts = 0;
  state.refetch.mockClear();
});
afterEach(cleanup);

describe("Jarvis home and explicit chats", () => {
  it("opens the permanent Jarvis conversation from bare home", async () => {
    mount("/");
    await waitFor(() =>
      expect(screen.getByLabelText("location")).toHaveTextContent(`/c/${jarvisFixture.session_id}`),
    );
    expect(state.mounts).toBe(1);
  });
  it.each(["/new", "/?project=demo"])(
    "preserves ordinary composer and its draft across creation from %s",
    (path) => {
      mount(path);
      fireEvent.change(screen.getByLabelText("draft"), { target: { value: "unsent draft" } });
      fireEvent.click(screen.getByText("create"));
      expect(screen.getByLabelText("location")).toHaveTextContent("/c/created");
      expect(screen.getByLabelText("draft")).toHaveValue("unsent draft");
      expect(state.mounts).toBe(1);
    },
  );
  it("preserves an explicit project deep link", () => {
    mount("/c/project");
    expect(screen.getByLabelText("location")).toHaveTextContent("/c/project");
  });
  it("offers activation without creating a session automatically", () => {
    state.data = { ...jarvisFixture, session_id: null };
    mount("/");
    expect(screen.getByRole("heading", { name: "Джарвис" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Открыть Джарвиса" })).toBeInTheDocument();
    expect(state.mounts).toBe(0);
  });
  it("shows retry on a failed profile request, even with cached data", () => {
    state.error = new Error("offline");
    mount("/");
    expect(screen.getByRole("alert")).toHaveTextContent("offline");
    fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
    expect(state.refetch).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("location")).toHaveTextContent("/");
    expect(state.mounts).toBe(0);
  });
});
