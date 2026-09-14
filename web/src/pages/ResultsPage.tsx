import { useEffect, useState } from "react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { authenticatedFetch } from "@/lib/identity";
import { Link } from "@/lib/routing";

interface WorkTask {
  id: string;
  goal: string;
  state: string;
  attempts: number;
  conversation_id: string | null;
  terminal_reason: string | null;
  created_at: number;
  closed_at: number | null;
  acceptance: { kind: string; spec: { path?: string } };
}
interface Check {
  id: string;
  attempt: number;
  outcome: string;
  provenance: string;
  evidence?: string;
  detail: { sha256?: string; path?: string; reason?: string };
}
interface Recovery {
  action: string;
  reason: string;
}
interface Metrics {
  declared?: number;
  closed?: number;
  verified_successes?: number;
  asserted_successes?: number;
  stalled_open?: number;
  attention_required?: number;
}

const states: Record<string, string> = {
  draft: "Ожидает подготовки",
  ready: "Ожидает продолжения",
  running: "В работе",
  succeeded: "Завершено",
  failed: "Остановлено с ошибкой",
  abandoned: "Отменено",
};
const reasons: Record<string, string> = {
  recovered_by_artifact_observation: "Восстановлено проверкой артефакта",
  draft_stalled: "Подготовка задачи остановилась",
  ready_stalled: "Задачу никто не продолжает",
  running_stalled: "Долго нет изменения состояния",
  "runner_loss:runner_exited": "Исполнитель завершился",
  "runner_loss:host_reported_dead": "Хост подтвердил остановку исполнителя",
  "runner_loss:host_reported_unknown": "Хост больше не знает этого исполнителя",
};
async function read<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await authenticatedFetch(url, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function evidenceLabel(task: WorkTask, check: Check): string {
  if (check.attempt !== task.attempts) return "Проверка относится к прошлой попытке";
  if (check.outcome !== "passed") return "Последняя проверка не подтвердила результат";
  if (check.provenance !== "platform_observed" && check.provenance !== "human_attested")
    return "По отчёту агента — без независимого подтверждения";
  if (task.state !== "succeeded") return "Проверка пройдена; задача ещё не завершена";
  return check.provenance === "platform_observed"
    ? "Подтверждено платформой"
    : "Подтверждено человеком";
}

export function ResultsPage() {
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [data, setData] = useState<{ tasks: WorkTask[]; metrics: Metrics } | null>(null);
  const [error, setError] = useState(false);
  const [selected, setSelected] = useState<WorkTask | null>(null);
  const [detail, setDetail] = useState<{ checks: Check[]; recovery: Recovery[] } | null>(null);
  const [detailError, setDetailError] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setData(null);
    setError(false);
    setSelected(null);
    Promise.all([
      read<{ data: WorkTask[] }>(`/v1/tasks?limit=25&offset=${offset}`, controller.signal),
      read<Metrics>("/v1/tasks/metrics", controller.signal),
    ])
      .then(([tasks, metrics]) => {
        if (!controller.signal.aborted) setData({ tasks: tasks.data, metrics });
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [offset, refresh]);

  useEffect(() => {
    const controller = new AbortController();
    setDetail(null);
    setDetailError(false);
    if (selected) {
      const id = encodeURIComponent(selected.id);
      Promise.all([
        read<{ data: Check[] }>(`/v1/tasks/${id}/acceptance-checks`, controller.signal),
        read<{ data: Recovery[] }>(`/v1/tasks/recovery?task_id=${id}`, controller.signal),
      ])
        .then(([checks, recovery]) => {
          if (!controller.signal.aborted)
            setDetail({ checks: checks.data, recovery: recovery.data });
        })
        .catch(() => {
          if (!controller.signal.aborted) setDetailError(true);
        });
    }
    return () => controller.abort();
  }, [selected, refresh]);

  const last = detail?.checks.at(-1);
  const recovery = detail?.recovery[0];
  return (
    <PageScroll contentClassName="px-6 py-6">
      <div className="mb-6 flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">Результаты работы</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Задачи, доказательства и работа, которой нужно внимание.
          </p>
        </div>
        <Button variant="outline" onClick={() => setRefresh((x) => x + 1)}>
          Обновить
        </Button>
      </div>
      {error ? (
        <div role="alert">
          Не удалось загрузить результаты. Проверьте подключение и версию платформы.
          <Button onClick={() => setRefresh((x) => x + 1)}>Повторить</Button>
        </div>
      ) : !data ? (
        <p role="status">Загружаю результаты…</p>
      ) : (
        <>
          <dl
            className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4"
            aria-label="Результаты за 7 дней и весь открытый backlog"
          >
            {(
              [
                ["Подтверждено за 7 дней", data.metrics.verified_successes],
                ["По отчёту агента за 7 дней", data.metrics.asserted_successes],
                ["Требуют внимания — за всё время", data.metrics.attention_required],
                ["Без движения более 6 часов — за всё время", data.metrics.stalled_open],
                ["Объявлено за 7 дней", data.metrics.declared],
              ] as const
            ).map(([label, value]) => (
              <div key={label} className="rounded-xl border p-4">
                <dt className="text-sm text-muted-foreground">{label}</dt>
                <dd className="mt-2 text-2xl font-semibold">{value ?? "—"}</dd>
              </div>
            ))}
          </dl>
          <div className="grid items-start gap-6 lg:grid-cols-2">
            <section aria-label="Все задачи">
              {!data.tasks.length ? (
                <p>Задач пока нет</p>
              ) : (
                <ul className="space-y-2">
                  {data.tasks.map((task) => (
                    <li key={task.id}>
                      <button
                        type="button"
                        className="w-full rounded-xl border p-4 text-left hover:bg-muted"
                        aria-pressed={selected?.id === task.id}
                        onClick={() => setSelected(task)}
                      >
                        <span className="block font-medium">{task.goal}</span>
                        <span className="text-sm text-muted-foreground">
                          {states[task.state] ?? task.state}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              <div className="mt-4 flex gap-2">
                <Button
                  variant="outline"
                  disabled={offset === 0}
                  onClick={() => setOffset((x) => Math.max(0, x - 25))}
                >
                  Назад
                </Button>
                <Button
                  variant="outline"
                  disabled={data.tasks.length < 25}
                  onClick={() => setOffset((x) => x + 25)}
                >
                  Далее
                </Button>
              </div>
            </section>
            <section className="rounded-xl border p-5" aria-label="Доказательства результата">
              {!selected ? (
                <p className="text-muted-foreground">
                  Выберите задачу, чтобы увидеть результат и доказательства.
                </p>
              ) : (
                <>
                  <h2 className="text-lg font-semibold">{selected.goal}</h2>
                  {selected.terminal_reason && (
                    <p className="mt-3">
                      {reasons[selected.terminal_reason] ?? selected.terminal_reason}
                    </p>
                  )}
                  {selected.closed_at != null && (
                    <p className="mt-2 text-sm text-muted-foreground">
                      От создания до закрытия:{" "}
                      {Math.max(0, selected.closed_at - selected.created_at)} с
                    </p>
                  )}
                  {selected.acceptance.spec.path && (
                    <p className="mt-3 break-all">Артефакт: {selected.acceptance.spec.path}</p>
                  )}
                  {detailError ? (
                    <p role="alert" className="mt-4">
                      Доказательства недоступны. Статус задачи пока не подтверждён этой страницей.
                    </p>
                  ) : !detail ? (
                    <p role="status">Загружаю доказательства…</p>
                  ) : (
                    <>
                      {!last ? (
                        <p className="mt-4">Проверок пока нет</p>
                      ) : (
                        <div className="mt-4 space-y-2">
                          <p>{evidenceLabel(selected, last)}</p>
                          <p className="break-all text-sm text-muted-foreground">
                            Проверка: {last.id}
                          </p>
                          {last.detail.sha256 && (
                            <div>
                              <p className="text-sm">Версия артефакта (SHA-256)</p>
                              <code className="break-all text-xs">{last.detail.sha256}</code>
                            </div>
                          )}
                          {last.evidence && (
                            <p className="break-all text-sm">Доказательство: {last.evidence}</p>
                          )}
                          {last.detail.reason && <p>{last.detail.reason}</p>}
                        </div>
                      )}
                      {recovery && (
                        <div className="mt-4 rounded-lg bg-muted p-3">
                          <p>{reasons[recovery.reason] ?? recovery.reason}</p>
                          <p className="mt-2 text-sm">
                            {recovery.action === "resume_check" &&
                            selected.acceptance.kind === "artifact"
                              ? "Можно повторно проверить сохранённый файл в исходном разговоре. Попросите Джарвиса проверить результат остановленной задачи."
                              : "Нужно решение в исходном разговоре. Автоматический повтор работы отключён."}
                          </p>
                        </div>
                      )}
                    </>
                  )}
                  {selected.conversation_id && (
                    <Link
                      className="mt-5 inline-block text-primary-on-surface underline"
                      to={`/c/${encodeURIComponent(selected.conversation_id)}`}
                    >
                      Открыть разговор
                    </Link>
                  )}
                </>
              )}
            </section>
          </div>
        </>
      )}
    </PageScroll>
  );
}
