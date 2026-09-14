import { useEffect } from "react";
import { OrbitIcon, ArrowUpRightIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useJarvis } from "@/hooks/useJarvis";
import { Link, useNavigate } from "@/lib/routing";
import { JarvisSidebarEntry } from "@/shell/JarvisSidebarEntry";

export function JarvisHomePage() {
  const profile = useJarvis();
  const navigate = useNavigate();
  useEffect(() => {
    if (!profile.error && profile.data?.session_id) {
      navigate(`/c/${encodeURIComponent(profile.data.session_id)}`, { replace: true });
    }
  }, [profile.error, profile.data?.session_id, navigate]);

  return (
    <section className="jarvis-home-intro relative flex min-h-0 flex-1 flex-col items-center justify-center overflow-y-auto px-6 py-14 text-center">
      <div
        className="pointer-events-none absolute inset-0"
        style={{
          background:
            "radial-gradient(ellipse at 50% 35%, color-mix(in srgb, var(--primary) 12%, transparent), transparent 65%)",
        }}
        aria-hidden="true"
      />
      <div className="relative flex w-full max-w-xl flex-col items-center gap-5">
        <span className="flex size-24 items-center justify-center rounded-[2rem] border border-primary/30 bg-primary/10 text-primary-on-surface shadow-[0_0_70px_-12px_var(--primary)]">
          <OrbitIcon className="size-12" aria-hidden="true" />
        </span>
        <p className="text-[10px] font-semibold tracking-[0.35em] text-muted-foreground">
          FAMILIAR STUDIO
        </p>
        <h1 className="text-5xl font-semibold tracking-tight sm:text-6xl">Джарвис</h1>
        <p className="max-w-md text-base leading-relaxed text-muted-foreground">
          Ваша идея начинается здесь. Обсудите задачу с Джарвисом — он соберёт совет и организует
          работу команды.
        </p>
        {profile.error ? (
          <div
            role="alert"
            className="space-y-3 rounded-2xl border border-destructive/30 p-4 text-sm"
          >
            <p>Не удалось открыть Джарвиса: {profile.error.message}</p>
            <Button variant="outline" onClick={() => void profile.refetch()}>
              Повторить
            </Button>
          </div>
        ) : profile.isPending || profile.data?.session_id ? (
          <p role="status" className="text-sm text-muted-foreground">
            Открываю ваш диалог…
          </p>
        ) : (
          <div className="w-full max-w-xs space-y-3">
            <JarvisSidebarEntry className="h-12 rounded-xl border border-primary/25 bg-primary/10 px-5" />
            <p className="text-xs text-muted-foreground">
              Выберите хост и рабочую папку один раз. Диалог и память сохранятся.
            </p>
          </div>
        )}
        <Link
          to="/new"
          className="inline-flex items-center gap-1.5 text-xs text-muted-foreground underline-offset-4 hover:text-foreground hover:underline"
        >
          Открыть отдельный чат <ArrowUpRightIcon className="size-3" aria-hidden="true" />
        </Link>
      </div>
    </section>
  );
}
