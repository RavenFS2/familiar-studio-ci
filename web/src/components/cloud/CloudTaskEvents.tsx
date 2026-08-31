import { Loader2Icon, TriangleAlertIcon } from "lucide-react";
import { CloudArtifactPanel } from "@/components/cloud/CloudArtifactPanel";
import { cloudTimestampMs } from "@/lib/cloudWorkflowDisplay";
import type { CloudEventList } from "@/lib/cloudWorkflowsApi";
import { absoluteTime } from "@/lib/relativeTime";

export function CloudTaskEvents({
  projectId,
  taskId,
  events,
  isLoading,
  isError,
}: {
  projectId: string;
  taskId: string;
  events: CloudEventList | undefined;
  isLoading: boolean;
  isError: boolean;
}) {
  if (isLoading) {
    return (
      <p className="flex items-center gap-2 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" />
        Loading events…
      </p>
    );
  }
  if (isError) {
    return (
      <p role="alert" className="flex items-center gap-2 text-ui text-destructive">
        <TriangleAlertIcon className="size-4" />
        Couldn’t load events.
      </p>
    );
  }
  const items = events?.data ?? [];
  if (items.length === 0) {
    return (
      <p className="text-ui text-muted-foreground" data-testid="cloud-events-empty">
        No provider events yet.
      </p>
    );
  }
  return (
    <ol className="flex flex-col gap-3" data-testid="cloud-events">
      {items.map((event) => {
        const at = cloudTimestampMs(event.occurred_at);
        return (
          <li key={event.id} className="rounded-lg border border-border p-3">
            <p className="text-ui">
              <span className="font-medium">{event.originator}</span>
              {at != null ? (
                <span className="text-muted-foreground"> · {absoluteTime(at)}</span>
              ) : null}
            </p>
            <p className="text-ui text-muted-foreground">{event.description}</p>
            {event.artifacts.length > 0 && (
              <div className="mt-2 flex flex-col gap-2">
                {event.artifacts.map((artifact) => (
                  <CloudArtifactPanel
                    key={artifact.id}
                    projectId={projectId}
                    taskId={taskId}
                    artifact={artifact}
                  />
                ))}
              </div>
            )}
          </li>
        );
      })}
      {events?.has_more && (
        <li className="text-sm text-muted-foreground">More events exist on the server.</li>
      )}
    </ol>
  );
}
