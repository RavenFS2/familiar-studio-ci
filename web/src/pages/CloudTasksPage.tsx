/**
 * Cloud workflow list (`/cloud`, `/cloud/:projectId`) — provider readiness,
 * a project-bound patch-only create form, and owner-private Jules tasks.
 */

import { useMemo, useState } from "react";
import { CloudIcon, Loader2Icon, TriangleAlertIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { CloudProviderReadiness } from "@/components/cloud/CloudProviderReadiness";
import { CloudTaskRow } from "@/components/cloud/CloudTaskRow";
import { CreateCloudTaskForm } from "@/components/cloud/CreateCloudTaskForm";
import { useNow } from "@/hooks/useNow";
import {
  useCloudProjects,
  useCloudProviderStatus,
  useCloudTasks,
  useCreateCloudTask,
} from "@/hooks/useCloudWorkflows";
import { cloudErrorCopy, cloudQueryErrorCopy, isProviderReady } from "@/lib/cloudWorkflowDisplay";
import {
  CLOUD_PROVIDER_HOPLITE,
  CLOUD_PROVIDER_JULES,
  type CloudProviderName,
} from "@/lib/cloudWorkflowsApi";
import { useNavigate, useParams } from "@/lib/routing";

export function CloudTasksPage() {
  const { projectId } = useParams<{ projectId?: string }>();
  const navigate = useNavigate();
  const now = useNow();
  const [providerName, setProviderName] = useState<CloudProviderName>(CLOUD_PROVIDER_JULES);
  // One query per provider (react-query keys them apart), so switching the
  // dialog's provider shows that provider's own readiness, not Jules'.
  const julesProvider = useCloudProviderStatus(CLOUD_PROVIDER_JULES);
  const hopliteProvider = useCloudProviderStatus(CLOUD_PROVIDER_HOPLITE);
  const provider = providerName === CLOUD_PROVIDER_HOPLITE ? hopliteProvider : julesProvider;
  const projects = useCloudProjects();
  const tasks = useCloudTasks(projectId);
  const createMutation = useCreateCloudTask();
  const [createOpen, setCreateOpen] = useState(false);

  const selectedProject = useMemo(
    () => (projects.data ?? []).find((project) => project.id === projectId) ?? null,
    [projects.data, projectId],
  );
  const ready = isProviderReady(provider.data);
  const canCreate = Boolean(projectId && ready && selectedProject);

  return (
    <PageScroll contentClassName="px-6" data-testid="cloud-tasks-page">
      <div className="mb-6 flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold">Cloud workflows</h1>
          <p className="text-ui text-muted-foreground">
            Run a Jules coding task from a project. Output is a patch; Studio does not open a pull
            request or merge anything.
          </p>
        </div>
        <Button
          data-testid="cloud-new-task"
          className="shrink-0"
          disabled={!canCreate}
          aria-describedby={!canCreate ? "cloud-create-disabled" : undefined}
          onClick={() => setCreateOpen(true)}
        >
          New cloud task
        </Button>
      </div>
      {!canCreate && (
        <p id="cloud-create-disabled" className="sr-only">
          {!projectId
            ? "Select a project first."
            : !ready
              ? cloudErrorCopy("cloud_provider_not_configured")
              : "Create is unavailable."}
        </p>
      )}

      <div className="mb-6 flex flex-col gap-4">
        <CloudProviderReadiness
          status={provider.data}
          isLoading={provider.isLoading}
          isError={provider.isError}
        />
        <div className="flex flex-col gap-1.5">
          <label htmlFor="cloud-project" className="text-ui font-medium leading-none">
            Project
          </label>
          <Select
            value={projectId ?? ""}
            onValueChange={(value) => navigate(`/cloud/${value}`)}
            disabled={projects.isLoading || (projects.data ?? []).length === 0}
          >
            <SelectTrigger
              id="cloud-project"
              data-testid="cloud-project-select"
              className="w-full sm:max-w-sm"
            >
              <SelectValue
                placeholder={projects.isLoading ? "Loading projects…" : "Select a project"}
              />
            </SelectTrigger>
            <SelectContent>
              {(projects.data ?? []).map((project) => (
                <SelectItem key={project.id} value={project.id}>
                  {project.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {projects.isError && (
            <p role="alert" className="text-sm text-destructive" data-testid="cloud-projects-error">
              {cloudQueryErrorCopy(projects.error, "Couldn't load projects.")}
            </p>
          )}
          {(projects.data ?? []).length === 0 && !projects.isLoading && !projects.isError && (
            <p className="text-sm text-muted-foreground" data-testid="cloud-no-projects">
              Create a project from the sidebar before starting a cloud task. Tasks are bound to a
              project you own.
            </p>
          )}
        </div>
      </div>

      {!projectId ? (
        <EmptyHint />
      ) : tasks.isError ? (
        <div
          role="alert"
          data-testid="cloud-tasks-error"
          className="flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          <TriangleAlertIcon className="size-4 shrink-0 text-destructive" />
          <span className="flex-1">
            {cloudQueryErrorCopy(tasks.error, "Couldn't load cloud tasks.")}
          </span>
          <Button variant="outline" size="sm" onClick={() => void tasks.refetch()}>
            Retry
          </Button>
        </div>
      ) : tasks.isLoading ? (
        <div className="flex items-center gap-2 py-12 text-ui text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading cloud tasks…
        </div>
      ) : (tasks.data ?? []).length === 0 ? (
        <div
          data-testid="cloud-tasks-empty"
          className="flex flex-col items-center gap-2 py-16 text-center text-muted-foreground"
        >
          <CloudIcon className="size-8" />
          <p className="text-ui">No cloud tasks in this project yet.</p>
        </div>
      ) : (
        <div className="flex flex-col gap-2" data-testid="cloud-tasks-list">
          {(tasks.data ?? []).map((task) => (
            <CloudTaskRow key={task.id} task={task} nowMs={now.getTime()} />
          ))}
        </div>
      )}

      {selectedProject && (
        <CreateCloudTaskForm
          open={createOpen}
          onOpenChange={(open) => {
            setCreateOpen(open);
            if (!open) createMutation.reset();
          }}
          projectName={selectedProject.name}
          provider={providerName}
          onProviderChange={setProviderName}
          providerStatus={provider.data}
          pending={createMutation.isPending}
          error={createMutation.error}
          onSubmit={(input) => {
            createMutation.mutate(
              { projectId: selectedProject.id, input },
              {
                onSuccess: (task) => {
                  setCreateOpen(false);
                  navigate(`/cloud/${task.project_id}/${task.id}`);
                },
              },
            );
          }}
        />
      )}
    </PageScroll>
  );
}

function EmptyHint() {
  return (
    <div
      data-testid="cloud-select-project"
      className="flex flex-col items-center gap-2 py-16 text-center text-muted-foreground"
    >
      <CloudIcon className="size-8" />
      <p className="text-ui">Select a project to list and create Jules patch tasks.</p>
    </div>
  );
}
