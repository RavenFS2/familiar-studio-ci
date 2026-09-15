import { afterEach, expect, it, vi } from "vitest";
import { activateJarvis, getJarvis, manageJarvis } from "./jarvisApi";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("./identity", () => ({ authenticatedFetch: fetchMock }));
afterEach(() => vi.clearAllMocks());
it("reads the owner profile with cancellation and no side effect", async () => {
  const signal = new AbortController().signal;
  fetchMock.mockResolvedValue(new Response(JSON.stringify({ session_id: null })));
  await expect(getJarvis(signal)).resolves.toEqual({ session_id: null });
  expect(fetchMock).toHaveBeenCalledWith("/v1/jarvis", { signal });
});
it("activates using only the chosen host and workspace, without choosing a model", async () => {
  fetchMock.mockResolvedValue(new Response("{}"));
  await activateJarvis({ host_id: "ubuntu", workspace: "/work/jarvis" });
  const [url, options] = fetchMock.mock.calls[0];
  expect(url).toBe("/v1/jarvis");
  expect(options.method).toBe("POST");
  expect(JSON.parse(options.body)).toEqual({ host_id: "ubuntu", workspace: "/work/jarvis" });
});
it("sends acknowledgement to the exact encoded Jarvis session", async () => {
  fetchMock.mockResolvedValue(new Response("{}"));
  await manageJarvis("session/a", "acknowledge", { event_id: "event-1" });
  const [url, options] = fetchMock.mock.calls[0];
  expect(url).toBe("/v1/jarvis/session%2Fa/manage");
  expect(JSON.parse(options.body)).toEqual({
    action: "acknowledge",
    payload: { event_id: "event-1" },
  });
});
it("surfaces server refusal without treating it as an absent profile", async () => {
  fetchMock.mockResolvedValue(
    new Response(JSON.stringify({ detail: "Нет доступа" }), { status: 403 }),
  );
  await expect(getJarvis()).rejects.toThrow("Нет доступа");
});
