import { render, screen, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { jarvisFixture } from "@/shell/JarvisPanel.fixture";
import { useProjectJarvis } from "./useProjectJarvis";

const api = vi.hoisted(() => vi.fn());
vi.mock("@/lib/jarvisApi", () => ({ getJarvis: api }));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});
function Probe({ id }: { id: string | null }) {
  const profile = useProjectJarvis(id);
  return <div>{profile.data?.project_title ?? "Загрузка"}</div>;
}
it("does not fetch ordinary chats and never shows cached project A while B is loading", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  api.mockResolvedValueOnce({ ...jarvisFixture, scope: "project", project_title: "Атлас" });
  const tree = (id: string | null) => (
    <QueryClientProvider client={client}>
      <Probe id={id} />
    </QueryClientProvider>
  );
  const view = render(tree(null));
  expect(api).not.toHaveBeenCalled();
  view.rerender(tree("jarvis-a"));
  await screen.findByText("Атлас");
  expect(api).toHaveBeenCalledWith(expect.any(AbortSignal), "jarvis-a");
  let finish!: (value: unknown) => void;
  api.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  view.rerender(tree("jarvis-b"));
  expect(screen.queryByText("Атлас")).not.toBeInTheDocument();
  await waitFor(() => expect(api).toHaveBeenCalledWith(expect.any(AbortSignal), "jarvis-b"));
  finish({ ...jarvisFixture, scope: "project", project_title: "Бореалис" });
  await screen.findByText("Бореалис");
});
