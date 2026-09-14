import { CloudTaskStateBadge } from "@/components/cloud/CloudTaskStateBadge";
import { Link } from "@/lib/routing";
import { cloudErrorCopy, cloudProviderLabel, cloudTimestampMs } from "@/lib/cloudWorkflowDisplay";
import type { CloudTask } from "@/lib/cloudWorkflowsApi";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";

export function CloudTaskRow({ task, nowMs }: { task: CloudTask; nowMs: number }) {
  const updatedMs = cloudTimestampMs(task.updated_at ?? task.created_at);
  return (
    <Link
      to={`/cloud/${task.project_id}/${task.id}`}
      data-testid="cloud-task-row"
      data-state={task.state}
      className={cn(
        "flex flex-col gap-1 rounded-lg border border-border bg-card px-4 py-3 transition-colors",
        "hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-ui">
          {task.source_id}
          <span className="text-muted-foreground">@{task.starting_branch}</span>
        </span>
        <CloudTaskStateBadge state={task.state} />
      </div>
      <p className="text-ui text-muted-foreground">
        {`${cloudProviderLabel(task.provider)} task`}
        {updatedMs != null ? ` · updated ${relativeTime(updatedMs, nowMs)}` : null}
        {task.error_code ? ` · ${cloudErrorCopy(task.error_code)}` : null}
      </p>
    </Link>
  );
}
