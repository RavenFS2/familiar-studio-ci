import { Badge } from "@/components/ui/badge";
import { RunningDot } from "@/components/RunningDot";
import { cloudStateLabel } from "@/lib/cloudWorkflowDisplay";
import type { CloudWorkflowState } from "@/lib/cloudWorkflowsApi";
import { cn } from "@/lib/utils";

const VARIANT: Record<CloudWorkflowState, string> = {
  creating: "border-transparent bg-muted text-muted-foreground",
  queued: "border-transparent bg-muted text-muted-foreground",
  planning: "border-transparent bg-brand-accent/15 text-brand-accent",
  awaiting_approval: "border-transparent bg-brand-accent/15 text-brand-accent",
  awaiting_input: "border-transparent bg-brand-accent/15 text-brand-accent",
  running: "border-transparent bg-brand-accent/15 text-brand-accent",
  paused: "border-transparent bg-muted text-muted-foreground",
  failed: "border-transparent bg-destructive/15 text-destructive",
  create_ambiguous: "border-transparent bg-destructive/15 text-destructive",
  completed: "border-transparent bg-muted text-foreground",
};

const LIVE = new Set<CloudWorkflowState>(["creating", "queued", "planning", "running"]);

export function CloudTaskStateBadge({ state }: { state: CloudWorkflowState }) {
  return (
    <Badge
      data-testid="cloud-task-state"
      data-state={state}
      className={cn("gap-1.5", VARIANT[state])}
    >
      {LIVE.has(state) && <RunningDot className="size-2" />}
      {cloudStateLabel(state)}
    </Badge>
  );
}
