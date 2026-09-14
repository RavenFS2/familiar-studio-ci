import { useId, useState, type FormEvent } from "react";
import { TriangleAlertIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Label } from "@/components/scheduled/Label";
import {
  cloudDeliveryCopy,
  cloudErrorCopy,
  cloudProviderLabel,
  isProviderReady,
  sourceReadinessCopy,
} from "@/lib/cloudWorkflowDisplay";
import {
  CLOUD_PROVIDER_HOPLITE,
  CLOUD_PROVIDER_NAMES,
  CloudWorkflowApiError,
  type CloudProviderName,
  type CloudProviderStatus,
  type CreateCloudWorkflowRequest,
} from "@/lib/cloudWorkflowsApi";

export interface CreateCloudTaskFormValues {
  source_id: string;
  starting_branch: string;
  prompt: string;
  title: string;
  base_sha: string;
}

const EMPTY: CreateCloudTaskFormValues = {
  source_id: "",
  starting_branch: "main",
  prompt: "",
  title: "",
  base_sha: "",
};

function validate(values: CreateCloudTaskFormValues): string | null {
  if (!values.source_id.trim()) return "Source id is required.";
  if (values.source_id.trim().length > 512) return "Source id is too long.";
  if (!values.starting_branch.trim()) return "Starting branch is required.";
  if (values.starting_branch.trim().length > 255) return "Starting branch is too long.";
  if (!values.prompt.trim()) return "Prompt is required.";
  if (values.prompt.length > 65_536) return "Prompt is too long.";
  if (values.title.trim().length > 256) return "Title is too long.";
  if (values.base_sha.trim()) {
    if (values.base_sha.trim().length < 7 || values.base_sha.trim().length > 64) {
      return "Base SHA must be 7–64 characters when set.";
    }
  }
  return null;
}

export function CreateCloudTaskForm({
  open,
  onOpenChange,
  projectName,
  provider,
  onProviderChange,
  providerStatus,
  pending,
  error,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectName: string;
  provider: CloudProviderName;
  onProviderChange: (provider: CloudProviderName) => void;
  providerStatus: CloudProviderStatus | undefined;
  pending: boolean;
  error: unknown;
  onSubmit: (input: Omit<CreateCloudWorkflowRequest, "output_mode">) => void;
}) {
  const titleId = useId();
  const sourceId = useId();
  const branchId = useId();
  const shaId = useId();
  const promptId = useId();
  const outputId = useId();
  const providerId = useId();
  const [values, setValues] = useState<CreateCloudTaskFormValues>(EMPTY);
  const [localError, setLocalError] = useState<string | null>(null);
  const ready = isProviderReady(providerStatus);
  const deliversPullRequest = providerStatus?.workflow === "pull_request_only";
  const apiError =
    error instanceof CloudWorkflowApiError
      ? cloudErrorCopy(error.code, error.message)
      : error
        ? "Could not create the cloud task."
        : null;

  function close(next: boolean) {
    onOpenChange(next);
    if (!next) {
      setValues(EMPTY);
      setLocalError(null);
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const message = validate(values);
    if (message) {
      setLocalError(message);
      return;
    }
    if (!ready) {
      setLocalError(cloudErrorCopy("cloud_provider_not_configured"));
      return;
    }
    setLocalError(null);
    onSubmit({
      provider,
      source_id: values.source_id.trim(),
      starting_branch: values.starting_branch.trim(),
      prompt: values.prompt,
      title: values.title.trim() || null,
      base_sha: values.base_sha.trim() || null,
    });
  }

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent
        className="max-h-[90vh] overflow-y-auto sm:max-w-lg"
        data-testid="cloud-create-dialog"
      >
        <DialogHeader>
          <DialogTitle>New cloud task</DialogTitle>
          <DialogDescription>
            {`Create a ${cloudProviderLabel(provider)} workflow in ${projectName}. `}
            {cloudDeliveryCopy(providerStatus)}
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="flex flex-col gap-4" data-testid="cloud-create-form">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={providerId}>Provider</Label>
            <Select
              value={provider}
              onValueChange={(value) => onProviderChange(value as CloudProviderName)}
              disabled={pending}
            >
              <SelectTrigger id={providerId} data-testid="cloud-provider-select">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {CLOUD_PROVIDER_NAMES.map((name) => (
                  <SelectItem key={name} value={name}>
                    {cloudProviderLabel(name)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <fieldset disabled={!ready || pending} className="flex flex-col gap-4">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={outputId}>Output</Label>
              <Input
                id={outputId}
                value={deliversPullRequest ? "pull request" : "patch"}
                readOnly
                data-testid="cloud-output-mode"
                aria-describedby={`${outputId}-help`}
              />
              <p id={`${outputId}-help`} className="text-sm text-muted-foreground">
                {cloudDeliveryCopy(providerStatus)}
              </p>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={sourceId}>{`${cloudProviderLabel(provider)} source id`}</Label>
              <Input
                id={sourceId}
                value={values.source_id}
                onChange={(e) => setValues((v) => ({ ...v, source_id: e.target.value }))}
                placeholder={
                  provider === CLOUD_PROVIDER_HOPLITE
                    ? "sources/hoplite/<project id>/owner/repo"
                    : "sources/github/owner/repo"
                }
                autoComplete="off"
                data-testid="cloud-source-id"
                aria-describedby={`${sourceId}-help`}
                componentId="cloud.source_id"
              />
              <p id={`${sourceId}-help`} className="text-sm text-muted-foreground">
                {sourceReadinessCopy(provider)}
              </p>
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={branchId}>Starting branch</Label>
                <Input
                  id={branchId}
                  value={values.starting_branch}
                  onChange={(e) => setValues((v) => ({ ...v, starting_branch: e.target.value }))}
                  data-testid="cloud-starting-branch"
                  componentId="cloud.starting_branch"
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={shaId}>Base SHA (optional)</Label>
                <Input
                  id={shaId}
                  value={values.base_sha}
                  onChange={(e) => setValues((v) => ({ ...v, base_sha: e.target.value }))}
                  data-testid="cloud-base-sha"
                  componentId="cloud.base_sha"
                />
              </div>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={titleId}>Title (optional)</Label>
              <Input
                id={titleId}
                value={values.title}
                onChange={(e) => setValues((v) => ({ ...v, title: e.target.value }))}
                data-testid="cloud-title"
                componentId="cloud.title"
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={promptId}>Prompt</Label>
              <Textarea
                id={promptId}
                value={values.prompt}
                onChange={(e) => setValues((v) => ({ ...v, prompt: e.target.value }))}
                data-testid="cloud-prompt"
                rows={6}
              />
            </div>
          </fieldset>
          {(localError || apiError) && (
            <div
              role="alert"
              data-testid="cloud-create-error"
              className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
            >
              <TriangleAlertIcon className="mt-0.5 size-4 shrink-0 text-destructive" />
              <span>{localError ?? apiError}</span>
            </div>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => close(false)}>
              Close
            </Button>
            <Button type="submit" data-testid="cloud-create-submit" disabled={!ready || pending}>
              {pending ? "Creating…" : "Create cloud task"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
