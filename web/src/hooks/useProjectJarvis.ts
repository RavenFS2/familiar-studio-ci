import { useQuery } from "@tanstack/react-query";
import { getJarvis } from "@/lib/jarvisApi";

export const projectJarvisQueryKey = (sessionId: string | null) =>
  ["project-jarvis-profile", sessionId] as const;

/** Separate caches prevent a project switch from displaying another project's memory. */
export function useProjectJarvis(sessionId: string | null) {
  return useQuery({
    queryKey: projectJarvisQueryKey(sessionId),
    queryFn: ({ signal }) => getJarvis(signal, sessionId!),
    enabled: Boolean(sessionId),
    staleTime: 15_000,
    retry: false,
    refetchInterval: (query) => (query.state.error ? false : 5_000),
    refetchIntervalInBackground: false,
  });
}
