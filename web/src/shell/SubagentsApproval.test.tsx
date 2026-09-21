import type { ComponentType, ReactNode } from "react";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as ChildSessionsModule from "@/hooks/useChildSessions";
import { useChildSessions, type ChildSessionInfo } from "@/hooks/useChildSessions";
import { useSession } from "@/hooks/useSession";
import type { ElicitationBlock } from "@/lib/blocks";
import type { Session } from "@/lib/types";
import type { ConversationsInfiniteData } from "@/lib/sessionListCache";
import { conversationRegistry } from "@/store/conversationRegistry";
import { SubagentsPanel } from "./SubagentsPanel";
import { SubagentsGraphView } from "./SubagentsGraphView";
import type { AgentNodeData } from "./subagentGraphLayout";

vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof ChildSessionsModule>()),
  useChildSessions: vi.fn(),
}));
vi.mock("@/hooks/useSession", () => ({ useSession: vi.fn() }));

// ReactFlow's canvas needs browser layout. Keep the real graph layout and
// product node renderer, replacing only the canvas that places the nodes.
vi.mock("@xyflow/react", () => ({
  ReactFlow: ({
    nodes,
    nodeTypes,
    children,
  }: {
    nodes: { id: string; type: string; data: AgentNodeData }[];
    nodeTypes: Record<string, ComponentType<{ data: AgentNodeData }>>;
    children: ReactNode;
  }) => (
    <div>
      {nodes.map((node) => {
        const NodeComponent = nodeTypes[node.type];
        return (
          <div key={node.id} data-testid={`graph-${node.id}`}>
            <NodeComponent data={node.data} />
          </div>
        );
      })}
      {children}
    </div>
  ),
  Background: () => null,
  Handle: () => null,
  Position: { Top: "top", Bottom: "bottom" },
  useReactFlow: () => ({ zoomIn: vi.fn(), zoomOut: vi.fn(), fitView: vi.fn() }),
}));

const completedChild: ChildSessionInfo = {
  id: "child",
  title: "reviewer:review",
  task_summary: "Review implementation",
  tool: "reviewer",
  session_name: "review",
  current_task_status: "completed",
  busy: false,
  last_message_preview: "Review completed; evidence is ready.",
  pending_elicitations_count: 0,
};
const children = [completedChild];
const noChildren: ChildSessionInfo[] = [];
let queryClient: QueryClient;

function updateRootList(
  source: "conversations" | "project-sessions",
  pending: number,
  status: "running" | "idle" = "running",
  updatedAt = Date.now(),
) {
  queryClient.setQueryData<ConversationsInfiniteData>(
    [source, "Aegis"],
    {
      pages: [
        {
          data: [
            {
              id: "root",
              object: "conversation",
              title: "Aegis",
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: 4,
              status,
              pending_elicitations_count: pending,
            },
          ],
          first_id: "root",
          last_id: "root",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    },
    { updatedAt },
  );
}

function rootSession(pending = true): Session {
  return {
    id: "root",
    agentId: "omni",
    agentName: "omni",
    runnerId: null,
    status: "running",
    createdAt: 0,
    title: null,
    labels: {},
    items: [],
    pendingElicitations: pending ? [{ elicitation_id: "approval" }] : [],
    permissionLevel: 4,
    parentSessionId: null,
    subAgentName: null,
    kind: "default",
  };
}

function approval(status: ElicitationBlock["status"] = "pending"): ElicitationBlock {
  return {
    type: "elicitation",
    ctx: { agent: null, depth: 0, turn: 1, timestamp: 0, responseId: "turn", itemId: null },
    elicitationId: "approval",
    message: "Approve the shell command",
    phase: "tool_call",
    policyName: "blast_radius",
    contentPreview: "shell command",
    requestedSchema: {},
    status,
    response: status === "responded" ? { action: "auto_resolved" } : null,
  };
}

beforeEach(() => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(useSession).mockReturnValue({ session: rootSession(), isLoading: false, error: null });
  vi.mocked(useChildSessions).mockImplementation((id) => ({
    children: id === "root" ? children : noChildren,
    isLoading: false,
    error: null,
  }));
});
afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  queryClient.clear();
});

describe.each(["list", "graph"] as const)("root approval in the %s view", (mode) => {
  function show() {
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          {mode === "list" ? (
            <SubagentsPanel conversationId="child" rootSessionId="root" />
          ) : (
            <SubagentsGraphView conversationId="child" rootSessionId="root" />
          )}
        </MemoryRouter>
      </QueryClientProvider>,
    );
    return within(screen.getByTestId(mode === "list" ? "subagent-main-row" : "graph-root"));
  }

  it("shows the parked root and keeps the completed child's result visible on cold load", () => {
    const root = show();
    expect(root.getByText("Needs response")).toBeVisible();
    expect(root.queryByTestId("running-dot")).toBeNull();
    expect(screen.getByText("Review completed; evidence is ready.")).toBeVisible();
    if (mode === "list") expect(screen.getByLabelText("Done")).toBeVisible();
  });

  it("shows an approval arriving after the snapshot, including while viewing a child", () => {
    vi.mocked(useSession).mockReturnValue({
      session: rootSession(false),
      isLoading: false,
      error: null,
    });
    const entry = conversationRegistry.acquire("root");
    entry.setState({ boundAgentId: "omni", sessionStatus: "running" });
    const root = show();
    expect(root.queryByText("Needs response")).toBeNull();
    act(() => entry.setState({ blocks: [approval()] }));
    expect(root.getByText("Needs response")).toBeVisible();
    expect(root.queryByTestId("running-dot")).toBeNull();
  });

  it.each(["running", "idle"] as const)(
    "resolves to %s without retaining the stale snapshot approval",
    (status) => {
      const entry = conversationRegistry.acquire("root");
      entry.setState({ boundAgentId: "omni", sessionStatus: "running", blocks: [approval()] });
      const root = show();
      expect(root.getByText("Needs response")).toBeVisible();
      act(() => entry.setState({ sessionStatus: status, blocks: [approval("responded")] }));
      expect(root.queryByText("Needs response")).toBeNull();
      if (status === "running") expect(root.getByTestId("running-dot")).toBeVisible();
      else expect(root.queryByTestId("running-dot")).toBeNull();
      expect(screen.getByText("Review completed; evidence is ready.")).toBeVisible();
    },
  );

  it("keeps snapshot approvals visible until the root transcript finishes loading", () => {
    conversationRegistry
      .acquire("root")
      .setState({ boundAgentId: "omni", loadingConversation: true });
    const root = show();
    expect(root.getByText("Needs response")).toBeVisible();
  });

  it("does not apply the viewed child's live approval to the root", () => {
    vi.mocked(useSession).mockReturnValue({
      session: rootSession(false),
      isLoading: false,
      error: null,
    });
    conversationRegistry
      .acquire("child")
      .setState({ boundAgentId: "reviewer", blocks: [approval()] });
    const root = show();
    expect(root.queryByText("Needs response")).toBeNull();
    expect(root.getByTestId("running-dot")).toBeVisible();
  });

  it("accepts snapshots without the optional pending approval field", () => {
    vi.mocked(useSession).mockReturnValue({
      session: { ...rootSession(false), pendingElicitations: undefined },
      isLoading: false,
      error: null,
    });
    const root = show();
    expect(root.queryByText("Needs response")).toBeNull();
    expect(root.getByTestId("running-dot")).toBeVisible();
  });

  it.each(["conversations", "project-sessions"] as const)(
    "tracks approval arrival and resolution from %s with no root stream",
    (source) => {
      vi.mocked(useSession).mockReturnValue({
        session: rootSession(false),
        isLoading: false,
        error: null,
      });
      updateRootList(source, 0);
      const root = show();
      expect(root.getByTestId("running-dot")).toBeVisible();
      act(() => updateRootList(source, 1));
      expect(root.getByText("Needs response")).toBeVisible();
      expect(root.queryByTestId("running-dot")).toBeNull();
      act(() => updateRootList(source, 0, "idle"));
      expect(root.queryByText("Needs response")).toBeNull();
      expect(root.queryByTestId("running-dot")).toBeNull();
      expect(screen.getByText("Review completed; evidence is ready.")).toBeVisible();
    },
  );

  it("keeps a resolved approval cleared after the root stream is evicted", () => {
    updateRootList("conversations", 0);
    conversationRegistry.acquire("root").setState({
      boundAgentId: "omni",
      sessionStatus: "running",
      blocks: [approval("responded")],
    });
    const root = show();
    expect(root.queryByText("Needs response")).toBeNull();
    act(() => conversationRegistry.release("root"));
    expect(root.queryByText("Needs response")).toBeNull();
    expect(root.getByTestId("running-dot")).toBeVisible();
  });

  it("uses the freshest list row when cached views disagree", () => {
    updateRootList("conversations", 1, "running", 100);
    updateRootList("project-sessions", 0, "running", 200);
    const root = show();
    expect(root.queryByText("Needs response")).toBeNull();
    expect(root.getByTestId("running-dot")).toBeVisible();
  });

  it("does not let an older list row hide a fresh snapshot approval", () => {
    updateRootList("conversations", 0, "running", 100);
    queryClient.setQueryData(["session", "root"], rootSession(), { updatedAt: 200 });
    const root = show();
    expect(root.getByText("Needs response")).toBeVisible();
  });
});
