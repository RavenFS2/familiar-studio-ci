import { CircleAlertIcon, CircleCheckIcon, Loader2Icon } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  CANCEL_UNSUPPORTED_COPY,
  NO_AUTO_PR_COPY,
  OWNER_PRIVATE_COPY,
  cloudDeliveryCopy,
  cloudProviderLabel,
  isProviderReady,
  providerReadinessMessage,
} from "@/lib/cloudWorkflowDisplay";
import type { CloudProviderStatus } from "@/lib/cloudWorkflowsApi";
import { cn } from "@/lib/utils";

export function CloudProviderReadiness({
  status,
  isLoading,
  isError,
}: {
  status: CloudProviderStatus | undefined;
  isLoading: boolean;
  isError: boolean;
}) {
  if (isLoading) {
    return (
      <div
        className="flex items-center gap-2 text-ui text-muted-foreground"
        data-testid="cloud-provider-loading"
      >
        <Loader2Icon className="size-4 animate-spin" />
        Checking cloud provider readiness…
      </div>
    );
  }

  if (isError || !status) {
    return (
      <Alert variant="destructive" data-testid="cloud-provider-error" role="alert">
        <CircleAlertIcon />
        <AlertTitle>Couldn’t load provider status</AlertTitle>
        <AlertDescription>
          Studio could not reach the cloud provider endpoint. Retry, or sign in if you were logged
          out.
        </AlertDescription>
      </Alert>
    );
  }

  const ready = isProviderReady(status);
  return (
    <Alert
      data-testid="cloud-provider-readiness"
      data-ready={ready ? "true" : "false"}
      className={cn(!ready && "border-destructive/30")}
    >
      {ready ? <CircleCheckIcon /> : <CircleAlertIcon />}
      <AlertTitle>
        {`${cloudProviderLabel(status.provider)} is ${ready ? "ready" : "not ready"}`}
      </AlertTitle>
      <AlertDescription>
        <p>{providerReadinessMessage(status)}</p>
        <ul className="mt-2 list-disc space-y-1 pl-4">
          <li>{cloudDeliveryCopy(status)}</li>
          {status.workflow !== "pull_request_only" && <li>{NO_AUTO_PR_COPY}</li>}
          <li>{CANCEL_UNSUPPORTED_COPY}</li>
          <li>{OWNER_PRIVATE_COPY}</li>
          {status.capabilities && (
            <li>
              Provider flags: patch {status.capabilities.patch ? "yes" : "no"}, pull request{" "}
              {status.capabilities.pull_request ? "yes" : "no"}, cancel{" "}
              {status.capabilities.cancel ? "yes" : "no"}.
            </li>
          )}
        </ul>
      </AlertDescription>
    </Alert>
  );
}
