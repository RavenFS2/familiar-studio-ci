import { useQuery } from "@tanstack/react-query";
import { getJarvis } from "@/lib/jarvisApi";

export const JARVIS_QUERY_KEY = ["jarvis-profile"] as const;
export function useJarvis(enabled = true, visibleSessionId?: string) {
  return useQuery({
    queryKey: JARVIS_QUERY_KEY,
    queryFn: ({ signal }) => getJarvis(signal),
    enabled,
    staleTime: 15_000,
    retry: false,
    refetchInterval: (query) =>
      !query.state.error &&
      visibleSessionId &&
      (query.state.data?.session_id === visibleSessionId ||
        query.state.data?.projects.some(
          (project) => project.jarvis_session_id === visibleSessionId,
        ))
        ? 5_000
        : false,
    refetchIntervalInBackground: false,
  });
}
