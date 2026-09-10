import { useQuery } from "@tanstack/react-query";
import { getProjectGovernance } from "@/lib/projectGovernanceApi";

/** One snapshot for the visible chat; background tabs never poll. */
export function useProjectGovernance(sessionId: string | null, enabled = true) {
  return useQuery({
    queryKey: ["project-governance", sessionId],
    queryFn: ({ signal }) => getProjectGovernance(sessionId!, signal),
    enabled: Boolean(sessionId) && enabled,
    staleTime: 4_000,
    refetchInterval: (query) => (query.state.error ? false : query.state.data ? 5_000 : 15_000),
    refetchIntervalInBackground: false,
    retry: false,
  });
}
