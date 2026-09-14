/**
 * Cloud task detail (`/cloud/:projectId/:taskId`) — truthful lifecycle,
 * events, bounded artifacts, and explicit unsupported-cancel / no-auto-PR
 * semantics. Never shows secret refs or task prompts (the API omits them).
 */

import { Loader2Icon, TriangleAlertIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { CloudProviderReadiness } from "@/components/cloud/CloudProviderReadiness";
import { CloudTaskEvents } from "@/components/cloud/CloudTaskEvents";
import { CloudTaskStateBadge } from "@/components/cloud/CloudTaskStateBadge";
import { useCloudEvents, useCloudProviderStatus, useCloudTask } from "@/hooks/useCloudWorkflows";
import { useNow } from "@/hooks/useNow";
import {
  CANCEL_UNSUPPORTED_COPY,
  CLOUD_LIFECYCLE_STEPS,
  NO_AUTO_PR_COPY,
  cloudDeliveryCopy,
  cloudErrorCopy,
  cloudProviderLabel,
  cloudLifecycleStatus,
  cloudQueryErrorCopy,
  cloudStateLabel,
  cloudTaskErrorCopy,
  cloudTimestampMs,
  isForkCloudState,
  isTerminalCloudState,
} from "@/lib/cloudWorkflowDisplay";
import { CLOUD_PROVIDER_JULES, safeProviderWebUrl } from "@/lib/cloudWorkflowsApi";
import { Link, useParams } from "@/lib/routing";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";

export function CloudTaskDetailPage() {
  const { projectId, taskId } = useParams<{ projectId: string; taskId: string }>();
  const now = useNow();
  const taskQuery = useCloudTask(projectId, taskId);
  const task = taskQuery.data;
  // The task names its provider; readiness for any other one is not this
  // task's story.
  const provider = useCloudProviderStatus(task?.provider ?? CLOUD_PROVIDER_JULES);
  const live = task ? !isTerminalCloudState(task.state) : true;
  const events = useCloudEvents(projectId, taskId, { poll: live, taskState: task?.state });
  const updatedMs = task ? cloudTimestampMs(task.updated_at ?? task.created_at) : null;

  if (taskQuery.isLoading) {
    return (
      <PageScroll contentClassName="px-6">
        <div className="flex items-center gap-2 py-12 text-ui text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading cloud task…
        </div>
      </PageScroll>
    );
  }

  if (taskQuery.isError || !task || !projectId || !taskId) {
    return (
      <PageScroll contentClassName="px-6">
        <div
          role="alert"
          className="flex items-center gap-2 text-ui"
          data-testid="cloud-task-missing"
        >
          <TriangleAlertIcon className="size-4 text-destructive" />
          {taskQuery.isError
            ? cloudQueryErrorCopy(taskQuery.error, cloudErrorCopy("not_found"))
            : cloudErrorCopy("not_found")}
        </div>
        <Button asChild variant="outline" className="mt-4">
          <Link to={projectId ? `/cloud/${projectId}` : "/cloud"}>Back to cloud tasks</Link>
        </Button>
      </PageScroll>
    );
  }

  const fork = isForkCloudState(task.state);
  const providerUrl = safeProviderWebUrl(task.web_url);

  return (
    <PageScroll contentClassName="px-6" data-testid="cloud-task-detail">
      <div className="mb-4">
        <Link
          to={`/cloud/${projectId}`}
          className="text-ui text-muted-foreground hover:text-foreground"
        >
          ← Cloud workflows
        </Link>
      </div>
      <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold break-all">{task.source_id}</h1>
          <p className="text-ui text-muted-foreground">
            {task.provider} · {task.starting_branch}
            {task.base_sha ? ` · ${task.base_sha.slice(0, 12)}` : ""}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <CloudTaskStateBadge state={task.state} />
          <Button
            type="button"
            variant="outline"
            disabled
            aria-disabled="true"
            aria-describedby="cloud-cancel-help"
            data-testid="cloud-cancel"
          >
            Cancel
          </Button>
        </div>
      </div>

      <p
        id="cloud-cancel-help"
        className="mb-4 text-sm text-muted-foreground"
        data-testid="cloud-cancel-help"
      >
        {CANCEL_UNSUPPORTED_COPY}
      </p>
      {live && (
        <p
          role="status"
          aria-live="polite"
          className="mb-4 text-ui"
          data-testid="cloud-live-status"
        >
          In progress — {cloudStateLabel(task.state)}
          {updatedMs != null ? ` · updated ${relativeTime(updatedMs, now.getTime())}` : ""}. Studio
          polls for the real Jules state and does not estimate a percent complete.
        </p>
      )}

      <ol
        className="mb-6 flex flex-wrap gap-2"
        aria-label="Task lifecycle"
        data-testid="cloud-lifecycle"
      >
        {CLOUD_LIFECYCLE_STEPS.map((step) => {
          const status = cloudLifecycleStatus(task.state, step);
          const current = status === "current" && !fork;
          const done = status === "done";
          return (
            <li
              key={step}
              aria-current={current ? "step" : undefined}
              data-step={step}
              data-status={status}
              className={cn(
                "rounded-full px-3 py-1 text-sm",
                current && "bg-foreground text-background",
                done && "bg-muted text-foreground",
                !current && !done && "bg-muted/50 text-muted-foreground",
              )}
            >
              {cloudStateLabel(step)}
            </li>
          );
        })}
        {fork && (
          <li
            aria-current="step"
            data-step={task.state}
            className="rounded-full bg-foreground px-3 py-1 text-sm text-background"
          >
            {cloudStateLabel(task.state)}
          </li>
        )}
      </ol>

      {(task.error || task.error_code) && (
        <div
          role="alert"
          data-testid="cloud-task-error"
          className="mb-6 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          {cloudTaskErrorCopy(task.error_code)}
        </div>
      )}

      <section className="mb-6 space-y-2 text-ui text-muted-foreground">
        <p>{cloudDeliveryCopy(provider.data)}</p>
        {provider.data?.workflow !== "pull_request_only" && <p>{NO_AUTO_PR_COPY}</p>}
        {providerUrl && (
          <p>
            Provider page:{" "}
            <a href={providerUrl} className="underline" rel="noreferrer noopener" target="_blank">
              {`Open in ${cloudProviderLabel(task.provider)}`}
            </a>
            {`. Opening ${cloudProviderLabel(task.provider)} does not merge anything from Studio.`}
          </p>
        )}
      </section>

      <CloudProviderReadiness
        status={provider.data}
        isLoading={provider.isLoading}
        isError={provider.isError}
      />

      <h2 className="mt-8 mb-3 text-lg font-semibold">Events</h2>
      <CloudTaskEvents
        projectId={projectId}
        taskId={taskId}
        events={events.data}
        isLoading={events.isLoading}
        isError={events.isError}
      />
    </PageScroll>
  );
}
