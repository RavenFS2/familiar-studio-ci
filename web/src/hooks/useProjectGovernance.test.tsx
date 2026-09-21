import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getProjectGovernance } from "@/lib/projectGovernanceApi";
import { useProjectGovernance } from "./useProjectGovernance";

vi.mock("@/lib/projectGovernanceApi", () => ({ getProjectGovernance: vi.fn() }));
const getState = vi.mocked(getProjectGovernance);
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0 } } });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

describe("useProjectGovernance", () => {
  it("fetches only the current visible chat and passes an abort signal", async () => {
    getState.mockResolvedValue(null);
    const { result, rerender } = renderHook(
      ({ id, enabled }) => useProjectGovernance(id, enabled),
      { wrapper: wrapper(), initialProps: { id: "root", enabled: false } },
    );
    expect(getState).not.toHaveBeenCalled();
    rerender({ id: "root", enabled: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(getState).toHaveBeenCalledWith("root", expect.any(AbortSignal));
    rerender({ id: "child", enabled: true });
    await waitFor(() => expect(getState).toHaveBeenCalledWith("child", expect.any(AbortSignal)));
  });

  it("does not retry failed requests in a loop, allows manual recovery", async () => {
    getState.mockRejectedValueOnce(new Error("offline")).mockResolvedValue(null);
    const { result } = renderHook(() => useProjectGovernance("root"), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(getState).toHaveBeenCalledTimes(1);
    await act(() => result.current.refetch());
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(getState).toHaveBeenCalledTimes(2);
  });

  it("never requests governance without a session", () => {
    renderHook(() => useProjectGovernance(null), { wrapper: wrapper() });
    expect(getState).not.toHaveBeenCalled();
  });
});
