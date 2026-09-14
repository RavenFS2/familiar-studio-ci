import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { OrbitIcon } from "lucide-react";
import { useNavigate, useParams } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useHosts } from "@/hooks/useHosts";
import { JARVIS_QUERY_KEY, useJarvis } from "@/hooks/useJarvis";
import { activateJarvis } from "@/lib/jarvisApi";
import { cn } from "@/lib/utils";
import { WorkspacePicker } from "./WorkspacePicker";

function JarvisWorkspaceForm({
  model,
  busy,
  onActivate,
}: {
  model: string;
  busy: boolean;
  onActivate: (input: { host_id: string; workspace: string }) => void;
}) {
  const [hostId, setHostId] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [browse, setBrowse] = useState(false);
  // Only the first-open chooser needs a host observer or filesystem listing.
  const hosts = useHosts();
  const selectedHost = hosts.data?.find(
    (host) => host.host_id === hostId && host.status === "online",
  );
  const validPath = /^(\/|[A-Za-z]:[\\/])/.test(workspace.trim());
  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (selectedHost && validPath && !busy)
          onActivate({ host_id: hostId, workspace: workspace.trim() });
      }}
    >
      <p className="text-sm text-muted-foreground">
        Модель: <span className="font-medium text-foreground">{model}</span>
      </p>
      {hosts.error && (
        <div role="alert" className="space-y-2 text-sm text-destructive">
          <p>{hosts.error.message}</p>
          <Button type="button" variant="outline" onClick={() => void hosts.refetch()}>
            Повторить
          </Button>
        </div>
      )}
      <label className="block space-y-1 text-sm">
        <span>Хост</span>
        <select
          className="h-9 w-full rounded-md border border-input bg-background px-3"
          value={hostId}
          disabled={busy}
          onChange={(event) => {
            setHostId(event.target.value);
            setWorkspace("");
            setBrowse(false);
          }}
        >
          <option value="">Выберите подключённый хост</option>
          {hosts.data?.map((host) => (
            <option key={host.host_id} value={host.host_id} disabled={host.status !== "online"}>
              {host.name}
              {host.status !== "online" ? " · офлайн" : ""}
            </option>
          ))}
        </select>
      </label>
      {!hosts.isPending &&
        !hosts.error &&
        !hosts.data?.some((host) => host.status === "online") && (
          <p role="status" className="text-sm text-muted-foreground">
            Подключите хост, чтобы открыть диалог.
          </p>
        )}
      <label className="block space-y-1 text-sm">
        <span>Рабочая папка</span>
        <Input
          value={workspace}
          disabled={!selectedHost || busy}
          placeholder="Абсолютный путь на выбранном хосте"
          onChange={(event) => setWorkspace(event.target.value)}
        />
      </label>
      <Button
        type="button"
        variant="outline"
        disabled={!selectedHost || busy}
        onClick={() => setBrowse(!browse)}
      >
        Выбрать папку
      </Button>
      {browse && selectedHost && (
        <WorkspacePicker
          key={hostId}
          hostId={hostId}
          onSelect={(path) => {
            setWorkspace(path);
            setBrowse(false);
          }}
        />
      )}
      <div className="flex justify-end">
        <Button type="submit" disabled={!selectedHost || !validPath || busy}>
          {busy ? "Открываю…" : "Открыть диалог"}
        </Button>
      </div>
    </form>
  );
}

export function JarvisSidebarEntry({
  className,
  onNavigate,
}: {
  className?: string;
  onNavigate?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const profile = useJarvis(open);
  const navigate = useNavigate();
  const { conversationId } = useParams<{ conversationId: string }>();
  const queryClient = useQueryClient();
  const activate = useMutation({
    mutationFn: activateJarvis,
    onSuccess: (data) => queryClient.setQueryData(JARVIS_QUERY_KEY, data),
  });
  useEffect(() => {
    if (!open || !profile.data?.session_id) return;
    setOpen(false);
    navigate("/c/" + encodeURIComponent(profile.data.session_id));
    onNavigate?.();
  }, [open, profile.data?.session_id, navigate, onNavigate]);
  const error = profile.error ?? activate.error;
  return (
    <>
      <Button
        type="button"
        variant="ghost"
        className={cn(
          "w-full justify-start gap-2 border-0 px-2 font-normal aria-[current=page]:bg-muted",
          className,
        )}
        aria-current={
          conversationId && conversationId === profile.data?.session_id ? "page" : undefined
        }
        onClick={() => {
          activate.reset();
          setOpen(true);
        }}
      >
        <OrbitIcon className="ui-icon text-primary-on-surface" />
        Джарвис
        <span className="ml-auto text-[10px] text-muted-foreground">Fable 5.1</span>
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Джарвис</DialogTitle>
            <DialogDescription>
              Постоянный управляющий проектами. Диалог, решения и память сохраняются между задачами.
            </DialogDescription>
          </DialogHeader>
          {profile.isPending && (
            <p role="status" className="text-sm text-muted-foreground">
              Открываю диалог…
            </p>
          )}
          {error && (
            <div role="alert" className="space-y-2 text-sm text-destructive">
              <p>{error.message}</p>
              {profile.error && (
                <Button variant="outline" onClick={() => void profile.refetch()}>
                  Повторить
                </Button>
              )}
            </div>
          )}
          {profile.data?.session_id === null && !profile.error && (
            <JarvisWorkspaceForm
              model={profile.data.model}
              busy={activate.isPending}
              onActivate={(input) => activate.mutate(input)}
            />
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
