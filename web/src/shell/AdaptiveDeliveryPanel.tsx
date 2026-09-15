import { useState } from "react";
import {
  pauseDelivery,
  rejectDeliveryProposal,
  type DeliveryProposal,
  type AdaptiveDeliveryGraph,
} from "@/lib/projectGovernanceApi";

export function DeliveryProposalPanel({
  proposal,
  sessionId,
  revision,
  onRefresh,
}: {
  proposal: DeliveryProposal;
  sessionId: string;
  revision: number;
  onRefresh?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reject = async () => {
    setBusy(true);
    setError(null);
    try {
      await rejectDeliveryProposal(sessionId, revision);
      onRefresh?.();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section
      aria-label="Предложение изменения графа"
      className="space-y-2 rounded border border-border p-3 text-xs"
    >
      <strong>Предложение контракта v{proposal.contract_version}</strong>
      <p>{proposal.outcome}</p>
      <p>Изменения ещё не применены к задачам.</p>
      {proposal.changes.map((change) => (
        <details key={change.node_id}>
          <summary>{change.node_id}: до → после</summary>
          <pre className="overflow-auto whitespace-pre-wrap">
            {JSON.stringify({ before: change.before, after: change.after }, null, 2)}
          </pre>
        </details>
      ))}
      <button
        type="button"
        disabled={busy}
        onClick={() => void reject()}
        className="rounded border border-border px-2 py-1"
      >
        Отклонить предложение
      </button>
      {error && <p role="alert">{error}</p>}
    </section>
  );
}

const labels: Record<string, string> = {
  queued: "Запланировано",
  claimed: "Допущено",
  launching: "Запускается",
  bound: "Работает",
  running: "Работает",
  self_checked: "Кандидат готов",
  review_passed: "Review пройден",
  review_recorded: "Review записан",
  integration_queued: "В очереди интеграции",
  integrated: "Собрано для приёмки",
  accepted: "Принято",
  uncertain: "Требует сверки",
  blocked: "Заблокировано",
  rejected: "Отклонено",
  failed: "Ошибка",
  completed: "Проверка завершена",
};

export function AdaptiveDeliveryPanel({
  graph,
  sessionId,
  revision = 0,
  onRefresh,
}: {
  graph: AdaptiveDeliveryGraph;
  sessionId?: string;
  revision?: number;
  onRefresh?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const tasks = [...Object.values(graph.nodes), ...Object.values(graph.gate_tasks ?? {})];
  const live = tasks.filter((node) =>
    ["claimed", "launching", "bound", "running"].includes(node.state),
  );
  const next = graph.contract.milestones.find(
    (milestone) => !graph.accepted_milestones.includes(milestone.id),
  );
  const prediction = graph.forecast;
  // Completed Task intervals are resource time; concurrent intervals are not TAR.
  const spent: Record<string, number> = {};
  const seen = new Set<string>();
  for (const task of [...tasks, ...(graph.task_history ?? [])]) {
    if (seen.has(task.task_id)) continue;
    seen.add(task.task_id);
    if (task.started_at == null || task.completed_at == null) continue;
    const phase =
      task.repair_of || task.role === "integration_repair"
        ? "Доработка"
        : ["integrator", "promoter"].includes(task.role ?? "")
          ? "Интеграция"
          : task.role
            ? "Проверка"
            : "Исполнение";
    spent[phase] = (spent[phase] ?? 0) + Math.max(0, task.completed_at - task.started_at);
    if (task.claimed_at != null)
      spent["Допуск"] = (spent["Допуск"] ?? 0) + Math.max(0, task.started_at - task.claimed_at);
  }
  const togglePause = async () => {
    if (!sessionId) return;
    setBusy(true);
    setError(null);
    try {
      await pauseDelivery(sessionId, !graph.paused, revision);
      onRefresh?.();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Не удалось изменить паузу");
    } finally {
      setBusy(false);
    }
  };
  return (
    <section
      aria-label="Адаптивная поставка"
      className="space-y-3 rounded-lg border border-border bg-background p-3 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong>
          Принято: {graph.accepted_milestones.length} / {graph.contract.milestones.length}
        </strong>
        {sessionId && (
          <button
            type="button"
            disabled={busy}
            onClick={() => void togglePause()}
            className="rounded border border-border px-2 py-1"
          >
            {graph.paused ? "Продолжить допуск" : "Приостановить допуск"}
          </button>
        )}
      </div>
      <p className="font-medium">{graph.contract.outcome}</p>
      <p className="text-muted-foreground">
        Контракт v{graph.contract.version} · Граф v{graph.graph_version} ·{" "}
        {graph.paused ? "Приостановлено" : "Допуск открыт"}
      </p>
      {next && <p>Следующий результат: {next.outcome}</p>}
      {graph.blocked_reason && (
        <p role="status" className="break-words text-destructive">
          {graph.blocked_reason}
        </p>
      )}
      {error && (
        <p role="alert" className="text-destructive">
          {error}
        </p>
      )}
      <p>
        Пишут: {live.filter((node) => !node.role).length} · Проверяют:{" "}
        {
          live.filter((node) =>
            ["reviewer", "qa", "adversary", "synthesizer"].includes(node.role ?? ""),
          ).length
        }{" "}
        · Владелец интеграции: {graph.contract.integration_owner}
      </p>
      {prediction && (
        <p>
          Прогноз остатка: {Math.round(prediction.range_s[0])}–{Math.round(prediction.range_s[1])} с
          · Уверенность: {Math.round(prediction.confidence * 100)}% · Критический путь:{" "}
          {prediction.critical_path.join(" → ") || "завершён"}
        </p>
      )}
      {graph.accepted_digest && graph.time_to_accepted_s != null && (
        <p>Время до принятого результата: {Math.round(graph.time_to_accepted_s)} с</p>
      )}
      {prediction?.assumptions?.length ? (
        <details>
          <summary>Допущения прогноза</summary>
          <ul>
            {prediction.assumptions.map((assumption) => (
              <li key={assumption}>{assumption}</li>
            ))}
          </ul>
        </details>
      ) : null}
      {graph.scheduling && Object.keys(graph.scheduling.marginal_gain_s).length > 0 && (
        <details>
          <summary>Прогноз пользы дополнительного исполнителя</summary>
          <ul>
            {Object.entries(graph.scheduling.marginal_gain_s).map(([id, gain]) => (
              <li key={id}>
                {id}: {Math.round(gain)} с · {graph.scheduling?.reasons[id] ?? "допустимый прогноз"}
              </li>
            ))}
          </ul>
        </details>
      )}
      <p className="text-muted-foreground">
        Недостаточно данных для измеренного сравнения производительности.
      </p>
      <details>
        <summary>Измеренное время завершённых задач и история</summary>
        <p>Суммарное время задач; параллельные интервалы могут пересекаться.</p>
        {Object.entries(spent).map(([phase, seconds]) => (
          <p key={phase}>
            {phase}: {Math.round(seconds)} с
          </p>
        ))}
        {!Object.keys(spent).length && <p>Завершённых измеренных интервалов пока нет.</p>}
        <p>Ожидание пользователя: нет отдельного измерения.</p>
        <p>Сохранённых предыдущих Task: {graph.task_history?.length ?? 0}</p>
      </details>
      <details>
        <summary className="cursor-pointer font-medium">Обязательные критерии качества</summary>
        <ul className="mt-2 space-y-1">
          {graph.contract.quality_floor.map((predicate) => (
            <li key={predicate.id}>
              {predicate.criterion} · Минимум: {predicate.minimum}
            </li>
          ))}
        </ul>
      </details>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <caption className="sr-only">Граф поставки и проверки</caption>
          <thead>
            <tr>
              <th className="p-1">Узел / Task</th>
              <th className="p-1">Владелец</th>
              <th className="p-1">Состояние</th>
            </tr>
          </thead>
          <tbody>
            {tasks.map((node) => (
              <tr
                key={node.id}
                className={prediction?.critical_path.includes(node.id) ? "bg-accent/40" : ""}
              >
                <td className="p-1">
                  <span title={node.task_id}>{node.id}</span>
                  <details>
                    <summary>Evidence</summary>
                    <p className="break-all">Task: {node.task_id}</p>
                    <p className="break-all">Check: {node.check_id ?? "нет"}</p>
                    <p className="break-all">
                      Маршрут: {node.route ?? "ещё не наблюдался"} · Модель:{" "}
                      {node.observed_model ?? "не подтверждена"}
                    </p>
                    <p className="break-all">
                      Scope: {node.delivery?.write_scope.join(", ") ?? "проверка"}
                    </p>
                    {node.reason && <p>{node.reason}</p>}
                  </details>
                </td>
                <td className="p-1">{node.member_id}</td>
                <td className="p-1">{labels[node.state] ?? node.state}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <details>
        <summary className="cursor-pointer">
          Очередь интеграции:{" "}
          {graph.integration_queue.filter((item) => item.state !== "integrated").length}
        </summary>
        <ul>
          {graph.integration_queue.map((item) => (
            <li key={item.id}>
              {item.node_id} · {labels[item.state] ?? item.state} ·{" "}
              <span title={item.expected_base}>{item.expected_base?.slice(0, 12)}</span>
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}
