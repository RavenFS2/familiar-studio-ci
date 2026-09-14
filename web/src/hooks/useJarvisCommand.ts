import { useMutation, useQueryClient } from "@tanstack/react-query";
import { manageJarvis, type JarvisProfile } from "@/lib/jarvisApi";
import { JARVIS_QUERY_KEY } from "./useJarvis";
import { projectJarvisQueryKey } from "./useProjectJarvis";

interface Command {
  sessionId: string;
  scope: "global" | "project";
  action: "pause" | "resume" | "acknowledge";
  payload: Record<string, string>;
}

export function useJarvisCommand(profile: JarvisProfile) {
  const queryClient = useQueryClient();
  const command = useMutation({
    mutationFn: async ({ sessionId, scope, action, payload }: Command) => {
      const data = await manageJarvis(sessionId, action, payload);
      if (data.session_id !== sessionId || (data.scope ?? "global") !== scope)
        throw new Error("Ответ команды не соответствует выбранному Джарвису.");
      return data;
    },
    onSuccess: (data, variables) => {
      // Mutation options can change while awaiting a response. Use the identity
      // captured at submission, never the currently rendered profile.
      queryClient.setQueryData(
        variables.scope === "project"
          ? projectJarvisQueryKey(variables.sessionId)
          : JARVIS_QUERY_KEY,
        data,
      );
      if (variables.scope === "project")
        void queryClient.invalidateQueries({ queryKey: JARVIS_QUERY_KEY, exact: true });
    },
  });
  return {
    ...command,
    execute(action: Command["action"], payload: Command["payload"] = {}) {
      if (!profile.session_id) return;
      command.mutate({
        sessionId: profile.session_id,
        scope: profile.scope ?? "global",
        action,
        payload,
      });
    },
  };
}
