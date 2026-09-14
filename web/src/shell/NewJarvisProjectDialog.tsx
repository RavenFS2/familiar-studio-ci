import { useEffect, useRef, useState } from "react";
import { FolderOpenIcon, MessageSquarePlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useHosts } from "@/hooks/useHosts";
import { createJarvisDiscussion, JarvisRequestError, type JarvisProfile } from "@/lib/jarvisApi";
import { WorkspacePicker } from "./WorkspacePicker";

interface DiscussionRequest {
  request_id: string;
  title: string;
  host_id: string;
  workspace: string;
}

export function NewJarvisProjectDialog({
  open,
  onOpenChange,
  profile,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  profile: JarvisProfile;
  onCreated: (result: { session_id: string; jarvis: JarvisProfile }) => void;
}) {
  const [title, setTitle] = useState("");
  const [hostId, setHostId] = useState(profile.host_id ?? "");
  const [workspace, setWorkspace] = useState(profile.workspace ?? "");
  const [browse, setBrowse] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState<DiscussionRequest | null>(null);
  const requestId = useRef<string | null>(null);
  const inFlight = useRef(false);
  const hosts = useHosts({ enabled: open });
  useEffect(() => {
    if (open && !requestId.current) {
      requestId.current = crypto.randomUUID();
      setTitle("");
      setHostId(profile.host_id ?? "");
      setWorkspace(profile.workspace ?? "");
    }
  }, [open, profile.host_id, profile.workspace]);
  const online = hosts.data?.some((host) => host.host_id === hostId && host.status === "online");
  const valid =
    !!title.trim() && !!online && !hosts.error && /^(\/|[A-Za-z]:[\\/])/.test(workspace.trim());
  const locked = busy || !!attempt;

  async function submit() {
    if (inFlight.current || (!attempt && !valid)) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    const body = attempt ?? {
      request_id: requestId.current ?? crypto.randomUUID(),
      title: title.trim(),
      host_id: hostId,
      workspace: workspace.trim(),
    };
    setAttempt(body);
    let result: { session_id: string; jarvis: JarvisProfile };
    try {
      result = await createJarvisDiscussion(body);
    } catch (cause) {
      if (cause instanceof JarvisRequestError && cause.status === 422) {
        // Validation runs before creation, so a corrected request can use a new key.
        requestId.current = crypto.randomUUID();
        setAttempt(null);
      }
      setError(cause instanceof Error ? cause.message : "Не удалось получить ответ сервера");
      return;
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
    requestId.current = null;
    setAttempt(null);
    setError(null);
    setTitle("");
    setBrowse(false);
    onOpenChange(false);
    onCreated(result);
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <div className="mb-2 flex size-10 items-center justify-center rounded-xl border border-primary/20 bg-primary/10 text-primary-on-surface">
            <MessageSquarePlusIcon className="size-5" aria-hidden="true" />
          </div>
          <DialogTitle>Новый проект</DialogTitle>
          <DialogDescription>
            Отдельный диалог с Джарвисом для идеи и плана проекта. После открытия отправьте первое
            сообщение, чтобы начать обсуждение.
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <label className="block space-y-1.5 text-sm">
            <span>Название проекта</span>
            <Input
              value={title}
              maxLength={200}
              disabled={locked}
              placeholder="Например, личный планер"
              onChange={(event) => setTitle(event.target.value)}
            />
          </label>
          <label className="block space-y-1.5 text-sm">
            <span>Хост</span>
            <select
              className="h-9 w-full rounded-md border border-input bg-background px-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              value={hostId}
              disabled={locked}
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
          {hosts.isPending && (
            <p role="status" className="text-sm text-muted-foreground">
              Загружаю хосты…
            </p>
          )}
          {!hosts.isPending && !hosts.error && !online && (
            <p role="status" className="text-sm text-muted-foreground">
              Хост не подключён. Выберите доступный хост или подключите его.
            </p>
          )}
          {hosts.error && (
            <div role="alert" className="space-y-2 text-sm text-destructive">
              <p>Не удалось загрузить хосты.</p>
              <Button type="button" variant="outline" onClick={() => void hosts.refetch()}>
                Обновить хосты
              </Button>
            </div>
          )}
          <label className="block space-y-1.5 text-sm">
            <span>Рабочая папка</span>
            <Input
              value={workspace}
              disabled={locked || !online}
              placeholder="Абсолютный путь на выбранном хосте"
              onChange={(event) => setWorkspace(event.target.value)}
            />
          </label>
          <Button
            type="button"
            variant="outline"
            disabled={locked || !online}
            onClick={() => setBrowse(!browse)}
          >
            <FolderOpenIcon className="size-4" aria-hidden="true" />
            Выбрать папку
          </Button>
          {browse && online && !locked && (
            <WorkspacePicker
              key={hostId}
              hostId={hostId}
              onSelect={(path) => {
                setWorkspace(path);
                setBrowse(false);
              }}
            />
          )}
          {error && (
            <div
              role="alert"
              className="space-y-2 rounded-lg border border-destructive/20 bg-destructive/5 p-3 text-sm"
            >
              <p className="text-destructive">{error}</p>
              {attempt && (
                <p className="text-muted-foreground">
                  Сервер мог уже создать диалог. Повторная попытка проверит тот же запрос; данные
                  сохранены при закрытии окна.
                </p>
              )}
            </div>
          )}
          <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Закрыть
            </Button>
            <Button type="submit" disabled={busy || (!attempt && !valid)}>
              {busy ? "Открываю обсуждение…" : attempt ? "Повторить запрос" : "Начать обсуждение"}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
