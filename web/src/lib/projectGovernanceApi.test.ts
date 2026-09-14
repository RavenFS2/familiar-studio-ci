import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import { getProjectGovernance } from "./projectGovernanceApi";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));
const fetch = vi.mocked(authenticatedFetch);
afterEach(() => vi.resetAllMocks());

describe("getProjectGovernance", () => {
  it("uses authenticated fetch with a session-scoped encoded path and preserves null", async () => {
    fetch.mockResolvedValue(new Response("null", { status: 200 }));
    expect(await getProjectGovernance("session/a")).toBeNull();
    expect(fetch).toHaveBeenCalledWith("/v1/project-governance/session%2Fa", { signal: undefined });
  });
  it("does not swallow authorization or server failures as an ordinary chat", async () => {
    fetch.mockResolvedValue(new Response("denied", { status: 403 }));
    await expect(getProjectGovernance("session")).rejects.toThrow("403");
  });
});
