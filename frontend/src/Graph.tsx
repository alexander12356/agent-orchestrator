import TokenUsage from './TokenUsage';
import { Background, Controls, Edge, Handle, MarkerType, Node, NodeProps, Position, ReactFlow } from '@xyflow/react';
import { CheckCircle2, Circle, CircleAlert, CirclePause, Clock, Flame, GitPullRequest, LoaderCircle, Lock, UserRound } from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api, fmtTokens, piControl, piResume, spentTokens, sumUsage } from './api';
import { Avatar, QuestionIcon } from './components';
import ArtifactEdge from './ArtifactEdge';
import Inspector, { InspectorTab } from './Inspector';
import RevisionWindow from './RevisionWindow';
import TaskDescription from './TaskDescription';
import WorkerStatus from './WorkerStatus';
import { Agent, PiAgent, PiRoot, PiSubagent, PiSubagentUsage, PiTask, Task, TokenUsage as Usage, WorkerHealth } from './types';

const titles = ['Тех. документация', 'Ревью документации', 'Реализация', 'Ревью реализации', 'PR · Человек'];
const envs = ['VDS', 'VDS', 'Local Unity Worker', 'VDS', 'GitHub'];

const waitingToStart = { icon: Clock, label: 'Ожидает запуска', color: 'text-slate-400' };
const upcomingStatus = { icon: Circle, label: 'Ожидает', color: 'text-slate-500' };
const stageStatuses: Record<string, { icon: typeof Circle | typeof QuestionIcon; label: string; color: string } | undefined> = {
  running: { icon: LoaderCircle, label: 'В работе', color: 'text-amber-300' },
  queued: { icon: Clock, label: 'В очереди', color: 'text-slate-400' },
  open: waitingToStart,
  stage_ready: waitingToStart,
  waiting_worker: { icon: Clock, label: 'Ждёт воркера', color: 'text-slate-400' },
  waiting_answer: { icon: QuestionIcon, label: 'Ждёт ответа', color: 'text-amber-300' },
  needs_human: { icon: UserRound, label: 'Нужен человек', color: 'text-amber-300' },
  waiting_pr: { icon: UserRound, label: 'Ожидание merge', color: 'text-amber-300' },
  paused: { icon: CirclePause, label: 'На паузе', color: 'text-amber-300' },
  error: { icon: CircleAlert, label: 'Ошибка', color: 'text-rose-400' },
  done: { icon: CheckCircle2, label: 'Пройден', color: 'text-emerald-500' },
  blocked_main: { icon: Lock, label: 'Ждёт зависимость', color: 'text-slate-400' },
};

type StageGraphNode = Node<{
  title: string;
  env: string;
  agent?: Agent;
  model?: string;
  status: string;
  attempts: number;
  usage: Usage | null;
  fallback: boolean;
  human: boolean;
}, 'stage'>;

function StageNode({ data: d, selected }: NodeProps<StageGraphNode>) {
  const { icon: StatusIcon, label, color } = stageStatuses[d.status] ?? upcomingStatus;
  const running = d.status === 'running';
  const attention = ['running', 'waiting_answer', 'needs_human'].includes(d.status);
  const total = spentTokens(d.usage ?? {});
  const missing = !!d.usage?.usage_partial && total === 0;
  return <div className={`card w-52 p-4 transition ${selected ? '!border-indigo-300 !bg-indigo-500/10 shadow-lg shadow-indigo-950 ring-2 ring-indigo-400/40' : attention ? '!border-amber-400/70' : d.status === 'done' ? '!border-emerald-700/70' : ''}`}>
    <Handle id="forward-target" type="target" position={Position.Top} className="!bg-slate-500"/>
    <Handle id="forward-source" type="source" position={Position.Right} className="!bg-slate-500"/>
    <Handle id="return-target" type="target" position={Position.Bottom} className="!bg-slate-500"/>
    <Handle id="return-source" type="source" position={Position.Left} className="!bg-slate-500"/>
    <div className="mb-3 flex items-start justify-between gap-2">
      <span className="text-xs font-semibold text-slate-200">{d.title}</span>
      <StatusIcon size={15} className={`shrink-0 ${color}${running ? ' motion-safe:animate-spin' : ''}`} aria-hidden="true"/>
    </div>
    <div className="flex items-center gap-2">{d.human ? <UserRound size={26} className="text-purple-400"/> : <Avatar agent={d.agent}/>}<div className="min-w-0"><div className="truncate text-[11px] text-slate-400">{d.human ? 'Ручной этап' : d.agent?.name || 'Не назначен'}</div><div className="mt-0.5 text-[9px] uppercase tracking-wide text-slate-600">{d.env}</div></div></div>
    {d.model && <div className="mt-2 truncate text-[10px] text-indigo-300" title={`Модель: ${d.model}`}>Модель: {d.model}</div>}
    <div className="mt-3 flex items-center justify-between gap-2 border-t border-slate-800 pt-2 text-[10px]">
      <div>
        <div className={color}>{label}{d.fallback && ' · Fallback'}</div>
        {!d.human && <div className="mt-1 text-slate-400">Попыток: {d.attempts}</div>}
      </div>
      <span className="flex shrink-0 items-center gap-1 text-orange-300/70" title={d.usage?.usage_partial ? 'Минимальный подтверждённый расход по всем попыткам' : 'Подтверждённый расход по всем попыткам'}><Flame size={11}/>{missing ? '—' : <>{d.usage?.usage_partial && '≥ '}{fmtTokens(total)}</>}</span>
    </div>
    {d.usage && <div className="mt-2 border-t border-slate-800 pt-2"><TokenUsage usage={d.usage}/></div>}
  </div>;
}

const piRoles = ['scout', 'planner', 'worker', 'architect', 'reviewer', 'worker-fast', 'auditor'] as const;
type PiRole = typeof piRoles[number];
const piRoleLabels: Record<PiRole, string> = {
  scout: 'Scout',
  planner: 'Planner',
  worker: 'Worker',
  architect: 'Architect',
  reviewer: 'Reviewer',
  'worker-fast': 'Worker-fast',
  auditor: 'Auditor',
};

const piRoleStatuses: Record<string, { label: string; color: string } | undefined> = {
  running: { label: 'Выполняется', color: 'text-amber-300' },
  completed: { label: 'Завершён', color: 'text-emerald-400' },
  failed: { label: 'Ошибка', color: 'text-rose-400' },
  active: { label: 'Активен', color: 'text-amber-300' },
  idle: { label: 'Ожидает', color: 'text-slate-500' },
  unknown: { label: 'Статус неизвестен', color: 'text-slate-500' },
  unconfirmed: { label: 'Статус не подтверждён', color: 'text-slate-500' },
};

const piNodeStatuses = {
  running: { label: 'Работает', color: 'text-amber-300' },
  idle: { label: 'Ожидает', color: 'text-slate-500' },
};

function piRoleOf(type?: string | null): PiRole | null {
  const value = (type ?? '').trim().toLowerCase();
  return (piRoles as readonly string[]).includes(value) ? value as PiRole : null;
}

function sortPiRuns(runs: PiSubagent[]) {
  return [...runs].sort((a, b) => (a.started_at ?? Number.MAX_SAFE_INTEGER) - (b.started_at ?? Number.MAX_SAFE_INTEGER));
}

function piRunLive(run: PiSubagent, active: boolean, roster: PiAgent[], runId?: string | null) {
  if (!active || run.status !== 'running') return false;
  if (run.source === 'worker' && runId && run.run_id && run.run_id !== runId) return false;
  return run.type === 'root' || (!!run.id && roster.some(agent => agent.id === run.id));
}

function sumPiUsage(runs: PiSubagent[]) {
  let input = 0, output = 0, cacheRead = 0, cacheWrite = 0, totalTokens = 0, hasUsage = false;
  let source: PiSubagentUsage['source'];
  for (const run of runs) {
    const usage = run.usage;
    if (!usage) continue;
    hasUsage = true;
    input += usage.input || 0;
    output += usage.output || 0;
    cacheRead += usage.cache_read || 0;
    cacheWrite += usage.cache_write || 0;
    totalTokens += usage.total_tokens || 0;
    source = usage.source;
  }
  if (!hasUsage) return null;
  return {
    usage: { input, output, cache_read: cacheRead, cache_write: cacheWrite, total_tokens: totalTokens, source },
    partial: runs.some(run => !run.usage),
  };
}

function PiRoleCard({ role, runs, roster, active, runId }: { role: PiRole; runs: PiSubagent[]; roster: PiAgent[]; active: boolean; runId?: string | null }) {
  const sorted = sortPiRuns(runs);
  const running = sorted.some(run => piRunLive(run, active, roster, runId));
  const statusKey = running ? 'running' : 'idle';
  const status = piNodeStatuses[statusKey];
  const StatusIcon = running ? LoaderCircle : Circle;
  const usage = sumPiUsage(sorted);
  const estimated = !!usage && (usage.partial || usage.usage.source === 'messages');
  const latest = sorted.at(-1);
  return <div className={`card relative flex h-full flex-col gap-2 p-3 transition ${running ? '!border-amber-400/70 ring-2 ring-amber-400/40' : ''}`}>
    <div className="flex items-start justify-between gap-2">
      <span className="text-xs font-semibold text-slate-200">{piRoleLabels[role]}</span>
      <StatusIcon size={15} className={`shrink-0 ${status.color}${statusKey === 'running' ? ' motion-safe:animate-spin' : ''}`} aria-hidden="true"/>
    </div>
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px]">
      <span className={status.color}>{status.label}</span>
      {roster.length > 0 && <span className="text-slate-500">· Активных: {roster.length}</span>}
      {sorted.length > 0 && <span className="text-slate-500">· Запусков: {sorted.length}</span>}
    </div>
    {roster.length > 0 && <div className="truncate text-[10px] text-slate-500" title={roster.map(agent => `${agent.id}${agent.parent_id ? ` ← ${agent.parent_id}` : ''}`).join(', ')}>Живые: {roster.map(agent => `${agent.id}${agent.parent_id ? ` ← ${agent.parent_id}` : ''}`).join(', ')}</div>}
    {latest?.model && <div className="truncate text-[10px] text-indigo-300" title={`Модель: ${latest.model}${latest.thinking ? ` · ${latest.thinking}` : ''}`}>Модель: {latest.model}{latest.thinking ? ` · ${latest.thinking}` : ''}</div>}
    <div className="mt-auto border-t border-slate-800 pt-2 text-[10px] text-slate-400">
      {usage ? <>{estimated ? '≥ ' : ''}{fmtTokens(usage.usage.total_tokens)} tok · Вход {usage.usage.input} · Выход {usage.usage.output} · Кэш {usage.usage.cache_read}/{usage.usage.cache_write}</> : 'Метрики: нет данных'}
    </div>
    {statusKey === 'running' && <span className="absolute -right-1.5 -top-1.5 flex h-3 w-3" aria-hidden="true"><span className="absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-70 motion-safe:animate-ping"/><span className="relative inline-flex h-3 w-3 rounded-full bg-amber-300"/></span>}
  </div>;
}

function PiV2Tree({ runsByRole, rosterByRole, root, active, runId, source, model }: {
  runsByRole: Record<PiRole, PiSubagent[]>;
  rosterByRole: Record<PiRole, PiAgent[]>;
  root: PiRoot | null;
  active: boolean;
  runId?: string | null;
  source: 'server' | 'worker';
  model?: string | null;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const roleRefs = useRef<(HTMLDivElement | null)[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const rootRunning = root?.status === 'running';
  const rootActiveRunning = active && rootRunning;
  const rootStatusKey = rootActiveRunning ? 'running' : 'idle';
  const rootStatus = piNodeStatuses[rootStatusKey];
  const RootStatusIcon = rootActiveRunning ? LoaderCircle : Circle;
  const thinking = root?.thinking;
  const rootUsage = root?.usage ?? null;
  const rootTotal = rootUsage ? rootUsage.input + rootUsage.output + rootUsage.cache_read + rootUsage.cache_write : null;

  useLayoutEffect(() => {
    const update = () => {
      const container = containerRef.current;
      const rootEl = rootRef.current;
      if (!container || !rootEl) return;
      const containerRect = container.getBoundingClientRect();
      const rootRect = rootEl.getBoundingClientRect();
      if (!containerRect.width || !containerRect.height || !rootRect.width || !rootRect.height) return;
      const fromX = rootRect.left + rootRect.width / 2 - containerRect.left;
      const fromY = rootRect.bottom - containerRect.top;
      const next: string[] = [];
      roleRefs.current.forEach(el => {
        if (!el) return;
        const rect = el.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const toX = rect.left + rect.width / 2 - containerRect.left;
        const toY = rect.top - containerRect.top;
        const midY = (fromY + toY) / 2;
        next.push(`M ${fromX} ${fromY} C ${fromX} ${midY}, ${toX} ${midY}, ${toX} ${toY}`);
      });
      setPaths(next);
    };
    update();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(update) : null;
    [containerRef.current, rootRef.current, ...roleRefs.current].forEach(el => el && observer?.observe(el));
    return () => observer?.disconnect();
  }, [runsByRole, rosterByRole, root, active]);

  return <div ref={containerRef} role="tree" aria-label="Исполнители Pi v2" className="relative p-4">
    <svg className="pointer-events-none absolute inset-0 h-full w-full" aria-hidden="true">{paths.map((d, index) => <path key={index} d={d} fill="none" stroke="#52617d" strokeWidth="1.5"/>)}</svg>
    <div ref={rootRef} role="treeitem" aria-level={1} aria-label="Оркестратор" className="card relative z-10 mx-auto w-52 p-3 text-center">
      <div className="text-sm font-semibold text-slate-100">Оркестратор</div>
      <div className="mt-1 text-[10px] uppercase tracking-wide text-slate-500">{source === 'server' ? 'Server · Документация' : 'Unity Worker · Реализация'}</div>
      <div className="mt-1 flex items-center justify-center gap-1 text-[10px]">
        <RootStatusIcon size={12} className={`shrink-0 ${rootStatus.color}${rootActiveRunning ? ' motion-safe:animate-spin' : ''}`} aria-hidden="true"/>
        <span className={rootStatus.color}>{rootStatus.label}</span>
      </div>
      {model && <div className="mt-1 truncate text-[10px] text-indigo-300" title={`Модель: ${model}${thinking ? ` · ${thinking}` : ''}`}>Модель: {model}{thinking ? ` · ${thinking}` : ''}</div>}
      <div className="mt-1 border-t border-slate-800 pt-1 text-[10px] text-slate-400">
        {rootUsage ? <>{rootUsage.source === 'messages' ? '≥ ' : ''}{fmtTokens(rootTotal ?? 0)} tok · Вход {rootUsage.input} · Выход {rootUsage.output} · Кэш {rootUsage.cache_read}/{rootUsage.cache_write}</> : 'Собственные токены: нет данных'}
      </div>
      {rootActiveRunning && <span className="absolute -right-1.5 -top-1.5 flex h-3 w-3" aria-hidden="true"><span className="absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-70 motion-safe:animate-ping"/><span className="relative inline-flex h-3 w-3 rounded-full bg-amber-300"/></span>}
    </div>
    <div className="relative z-10 mt-14 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-7">
      {piRoles.map((role, index) => <div key={role} ref={el => { roleRefs.current[index] = el; }} role="treeitem" aria-level={2} aria-label={piRoleLabels[role]}><PiRoleCard role={role} runs={runsByRole[role]} roster={rosterByRole[role]} active={active} runId={runId}/></div>)}
    </div>
  </div>;
}

function PiRunHistory({ runs, roots = [], roster = [], active, runId, source }: {
  runs: PiSubagent[];
  roots?: PiRoot[];
  roster?: PiAgent[];
  active: boolean;
  runId?: string | null;
  source: 'server' | 'worker';
}) {
  const rootRuns: PiSubagent[] = roots.map(root => ({
    id: root.run_id ?? 'root',
    type: 'root',
    status: root.status,
    model: root.model,
    thinking: root.thinking,
    requested_thinking: root.requested_thinking,
    started_at: root.started_at,
    completed_at: root.completed_at,
    usage: root.usage,
    source: root.source,
    run_id: root.run_id,
  }));
  const sorted = sortPiRuns([...rootRuns, ...runs]);
  if (!sorted.length) return <p className="px-4 py-3 text-[11px] text-slate-600">Телеметрия по источнику {source === 'server' ? 'Server' : 'Unity Worker'} отсутствует</p>;
  return <ol className="space-y-2 px-4 pb-3">
    {sorted.map((run, index) => {
      const role = piRoleOf(run.type);
      const statusKey = run.status === 'running' && !piRunLive(run, active, roster, runId) ? 'unconfirmed' : run.status ?? '';
      const status = piRoleStatuses[statusKey] ?? { label: run.status || 'Статус неизвестен', color: 'text-slate-500' };
      const usage = run.usage;
      const total = usage ? usage.input + usage.output + usage.cache_read + usage.cache_write : null;
      const label = run.type === 'root' ? 'Оркестратор' : role ? piRoleLabels[role] : run.type || 'Субагент';
      return <li key={`${run.run_id ?? 'live'}:${run.id}:${index}`} className="rounded border border-slate-800 bg-slate-900/40 px-3 py-2 text-[11px]">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="font-semibold text-slate-200">{label}</span>
          {run.type !== 'root' && !role && run.type && <span className="badge badge-gray">{run.type}</span>}
          <span className={status.color}>{status.label}</span>
          {run.run_id && <code className="font-mono text-[10px] text-slate-500">{run.run_id}</code>}
          {run.type !== 'root' && <code className="font-mono text-[10px] text-slate-600">{run.id}</code>}
        </div>
        {run.model && <div className="mt-1 truncate text-indigo-300" title={`Модель: ${run.model}${run.thinking ? ` · ${run.thinking}` : ''}`}>Модель: {run.model}{run.thinking ? ` · ${run.thinking}` : ''}</div>}
        <div className="mt-1 text-slate-400">{usage ? <>{usage.source === 'messages' ? '≥ ' : ''}{fmtTokens(total ?? 0)} tok · Вход {usage.input} · Выход {usage.output} · Кэш {usage.cache_read}/{usage.cache_write}</> : 'Метрики: нет данных'}</div>
      </li>;
    })}
  </ol>;
}

const nodeTypes = { stage: StageNode };
const edgeTypes = { artifact: ArtifactEdge };

const piPhases: Record<string, string> = {
  plan: 'Планирование', plan_review: 'Ревью плана', dispatch: 'Ожидание Unity Worker',
  submitted: 'Выполнение на Unity Worker', review: 'Ревью отправленного коммита',
  pr: 'Открытие черновика PR', publishing_question: 'Отправка вопросов в YouGile',
  question: 'Ожидание ответа в YouGile', operator: 'Ожидание оператора',
  stopping: 'Остановка…', stopped: 'Остановлено', done: 'Черновик PR открыт',
};

// Continue kinds that resume an already-saved realization (confirmed Unity timeout
// checkpoint or an operator stop of a submitted worker); every other continue flow keeps
// the generic wording.
const piContinueSavedKinds = ['worker_timeout_resume', 'worker_stop_resume'];

function piContinueLabel(control?: { enabled: boolean; kind?: string | null } | null) {
  return control?.enabled && control.kind && piContinueSavedKinds.includes(control.kind) ? 'Продолжить с сохранённых файлов' : 'Продолжить';
}

// A stop of a running Unity worker is only requested: the server acknowledges it and
// confirms the stop later, so the operator must not read it as an already stopped stage.
function piStopMessage(status: string) {
  if (status === 'stop_requested') return 'Остановка запрошена';
  if (status === 'deferred') return 'Остановка будет выполнена на безопасной границе';
  return 'Этап остановлен';
}

const piStopReasonLabels: Record<string, string> = {
  timeout: 'Тайм-аут выполнения',
  operator_stop: 'Остановлено оператором',
  provider: 'Сбой провайдера модели',
  aborted: 'Запуск прерван',
  disconnect: 'Соединение с исполнителем прервано',
  unknown: 'Точная причина неизвестна',
};

const piStopReasonPattern = new RegExp(`(?<![a-z0-9_])(${Object.keys(piStopReasonLabels).join('|')})(?![a-z0-9_])`, 'i');

function piStopReasonLabel(reason?: string | null) {
  const detail = (reason ?? '').trim();
  if (!detail) return 'Причина не указана';
  const key = piStopReasonPattern.exec(detail)?.[1].toLowerCase();
  return key ? piStopReasonLabels[key] : 'Причина не распознана — проверьте детали ниже';
}

function PiStopReason({ reason }: { reason?: string | null }) {
  const detail = (reason ?? '').trim();
  return <section aria-label="Причина остановки" className="border-b border-amber-700/60 bg-amber-950/30 px-4 py-3">
    <div className="flex items-center gap-2 text-xs font-semibold text-amber-200"><CircleAlert size={15} className="shrink-0" aria-hidden="true"/><span>Причина остановки</span></div>
    <p className="mt-1 text-xs text-amber-100">{piStopReasonLabel(detail)}</p>
    {detail && <p className="mt-1 break-words text-[11px] text-amber-200/70">{detail}</p>}
  </section>;
}

// A submitted Pi task whose worker never reported a confirmed commit needs an operator
// decision: either a full worker re-run or a manually verified SHA.
export function piReconcileVisible(pi: Pick<PiTask, 'phase' | 'held_from' | 'run_id'>) {
  return pi.phase === 'operator' && pi.held_from === 'submitted' && typeof pi.run_id === 'string' && pi.run_id.length > 0;
}

export function isValidSha(value: string) {
  return /^[0-9a-f]{40}$/.test(normalizeSha(value));
}

function normalizeSha(value: string) {
  return value.trim().toLowerCase();
}

export function piWorkerFailureLabel(reason?: string | null) {
  const key = (reason ?? '').trim().toLowerCase();
  const label: string | undefined = piStopReasonLabels[key];
  return label ?? piStopReasonLabels.unknown;
}

function PiReconcileWorker({ task, pi, reload, notify, workerOnline }: { task: Task; pi: PiTask; reload: () => void; notify: (message: string, kind?: 'success' | 'error') => void; workerOnline?: boolean | null }) {
  const [sha, setSha] = useState('');
  const [busy, setBusy] = useState(false);
  async function retryWorker() {
    if (!window.confirm('Запустить воркера заново с тем же утверждённым планом? Это полный повторный прогон.')) return;
    setBusy(true);
    try {
      await piResume(task.id, { run_id: pi.run_id, retry_worker: true });
      notify('Воркер поставлен в очередь на повторный прогон' + (workerOnline === false ? '; запустится автоматически при подключении Pi Worker' : ''));
      reload();
    } catch (error) {
      notify(`Повторить воркера: ${error instanceof Error ? error.message : String(error)}`, 'error');
      reload();
    }
    finally { setBusy(false); }
  }
  async function confirmSha() {
    if (!isValidSha(sha)) { notify('Введите полный 40-символьный SHA', 'error'); return; }
    setBusy(true);
    try {
      await piResume(task.id, { run_id: pi.run_id, confirmed_sha: normalizeSha(sha) });
      notify('SHA подтверждён — открывается черновик PR');
      reload();
    } catch (error) { notify(`Подтвердить SHA: ${error instanceof Error ? error.message : String(error)}`, 'error'); reload(); }
    finally { setBusy(false); }
  }
  return <section aria-label="Сверка результата Unity Worker" className="border-b border-amber-700/60 bg-amber-950/30 px-4 py-3">
    <div className="flex items-center gap-2 text-xs font-semibold text-amber-200"><CircleAlert size={15} className="shrink-0" aria-hidden="true"/><span>Сверка результата Unity Worker</span></div>
    <p className="mt-1 text-xs text-amber-100">Причина: {piWorkerFailureLabel(pi.worker_failure_reason)}</p>
    {pi.worker_error && <p className="mt-1 break-words text-xs text-amber-50">Ошибка воркера: {pi.worker_error}</p>}
    {pi.dispatch_error && <p className="mt-1 break-words text-xs text-amber-50">Ошибка отправки: {pi.dispatch_error}</p>}
    <p className="mt-1 text-[11px] text-amber-200/70">Воркер не вернул подтверждённый коммит. Проверьте журнал воркера и ветку задачи на remote, затем выберите одно действие.</p>
    <div className="mt-3 flex flex-wrap items-end gap-2">
      <button className="btn !px-2 !py-1 text-[11px]" disabled={busy} title="Новый полный прогон воркера с тем же утверждённым планом (новый run_id)" onClick={retryWorker}>Повторить воркера</button>
      <input className="!w-auto min-w-64 !px-2 !py-1 font-mono text-[11px]" placeholder="SHA успешного коммита (40 hex)" value={sha} onChange={event => setSha(event.target.value)} aria-label="SHA успешного коммита"/>
      <button className="btn !px-2 !py-1 text-[11px]" disabled={busy} title="Ветка на remote должна указывать на этот SHA; откроется черновик PR без отдельного ревью" onClick={confirmSha}>Подтвердить SHA</button>
    </div>
  </section>;
}

function PiRoster({ title, agents }: { title: string; agents: PiAgent[] }) {
  return <section className="rounded border border-slate-800 p-4"><h3>{title}</h3>
    {agents.length ? <ul>{agents.map(agent => <li key={agent.id} className="text-sm text-slate-400">{agent.type} · {agent.id}{agent.parent_id && ` ← ${agent.parent_id}`}</li>)}</ul>
      : <p className="text-sm text-slate-500">Нет активных субагентов</p>}
  </section>;
}

function PiGraph({ task, pi, reload, notify }: { task: Task; pi: PiTask; reload: () => void; notify: (message: string, kind?: 'success' | 'error') => void }) {
  const [continuing, setContinuing] = useState(false);
  const status = task.merged_to_main ? 'Влито в main' : task.status === 'pi_queued' && task.dependencies.some(d => !d.merged_to_main)
    ? 'Ожидание зависимостей' : task.status === 'pi_queued' ? 'В очереди' : piPhases[pi.phase] ?? pi.phase;
  async function resumeSession() {
    setContinuing(true);
    try {
      await api(`/tasks/${task.id}/pi/resume`, { method: 'POST', body: '{}' });
      notify('Сессия Pi продолжена');
      reload();
    } catch (error) { notify(error instanceof Error ? error.message : String(error), 'error'); }
    finally { setContinuing(false); }
  }
  return <div className="grid gap-4 p-5">
    <div role="status"><strong>Pi · {status}</strong>{pi.sha && <p>Коммит: <code>{pi.sha}</code></p>}</div>
    {pi.phase === 'operator' && <p>{task.hold_reason}{pi.run_id && <> · <code>{pi.run_id}</code></>}</p>}
    {pi.resume_session && <button disabled={continuing} onClick={resumeSession}>Продолжить сессию</button>}
    {pi.questions?.length ? <ul>{pi.questions.map((question, i) => <li key={i}>{question}</li>)}</ul> : null}
    {task.pr_url && <a className="text-indigo-400" href={task.pr_url} target="_blank" rel="noreferrer">Открыть PR</a>}
    <div className="grid gap-3 md:grid-cols-2">
      <PiRoster title="Серверный Pi" agents={pi.server_agents}/>
      <PiRoster title="Локальный Unity Worker" agents={pi.worker_agents}/>
    </div>
  </div>;
}

function PiQuestions({ pi }: { pi: PiTask }) {
  return <section className="mb-6">
    <div className="mb-2 text-[10px] uppercase tracking-widest text-indigo-400">Вопросы и ответы</div>
    {pi.questions?.length ? <ul className="space-y-2">
      {pi.questions.map((question, index) => <li key={index} className="rounded-lg border border-slate-800 bg-slate-900/50 p-3 text-xs leading-5 text-slate-300">{question}</li>)}
    </ul> : <p className="text-[11px] text-slate-600">Опубликованных вопросов нет</p>}
    {!!pi.answers?.length && <div className="mt-4">
      <h3 className="mb-2 text-xs font-medium text-slate-300">Принятые ответы</h3>
      <div className="space-y-2">{pi.answers.map((answer, index) => <div key={index} className="rounded-lg border border-emerald-800/60 bg-emerald-950/30 p-3 text-xs leading-5 text-slate-300">{answer.answer}</div>)}</div>
    </div>}
  </section>;
}

function PiV2Graph({ task, pi, reload, notify, workerHealth }: { task: Task; pi: PiTask; reload: () => void; notify: (message: string, kind?: 'success' | 'error') => void; workerHealth?: { pi_worker_online?: boolean } | null }) {
  const [tab, setTab] = useState<'documentation' | 'implementation'>('documentation');
  const [continuing, setContinuing] = useState(false);
  useEffect(() => setTab('documentation'), [task.id]);
  const status = task.merged_to_main ? 'Влито в main' : task.status === 'pi_queued' && task.dependencies.some(d => !d.merged_to_main)
    ? 'Ожидание зависимостей' : task.status === 'pi_queued' ? 'В очереди' : pi.stopping ? 'Остановка запрошена' : piPhases[pi.phase] ?? pi.phase;
  const prStatus = task.merged_to_main ? 'Влито в main' : pi.phase === 'done' ? 'Черновик PR открыт' : pi.phase === 'pr' ? 'Открытие черновика PR' : 'Ожидается';
  const held = ['operator', 'stopped'].includes(pi.phase) || ['needs_human', 'paused', 'error'].includes(task.status);
  const source = tab === 'documentation' ? 'server' as const : 'worker' as const;
  const roster = source === 'server' ? pi.server_agents : pi.worker_agents;
  const sourceRuns = useMemo(() => (pi.subagents ?? []).filter(agent => agent.source === source), [pi.subagents, source]);
  const sourceRoots = useMemo(() => (pi.roots ?? []).filter(root => root.source === source), [pi.roots, source]);
  const activeSource = tab === 'documentation'
    ? ['plan', 'plan_review', 'review'].includes(pi.phase)
    : pi.phase === 'submitted';
  const root = useMemo(() => {
    const sorted = [...sourceRoots].sort((a, b) => (a.started_at ?? 0) - (b.started_at ?? 0));
    if (source === 'worker' && pi.run_id) {
      return sorted.find(item => item.run_id === pi.run_id) ?? sorted.at(-1) ?? null;
    }
    return sorted.at(-1) ?? null;
  }, [sourceRoots, source, pi.run_id]);
  const rootModel = root?.model?.trim() || (source === 'server' ? pi.orchestrator_model?.trim() || null : null);
  const runsByRole = useMemo(() => {
    const map = Object.fromEntries(piRoles.map(role => [role, [] as PiSubagent[]])) as Record<PiRole, PiSubagent[]>;
    for (const run of sourceRuns) {
      const role = piRoleOf(run.type);
      if (role) map[role].push(run);
    }
    return map;
  }, [sourceRuns]);
  const rosterByRole = useMemo(() => {
    const map = Object.fromEntries(piRoles.map(role => [role, [] as PiAgent[]])) as Record<PiRole, PiAgent[]>;
    for (const agent of roster) {
      const role = piRoleOf(agent.type);
      if (role) map[role].push(agent);
    }
    return map;
  }, [roster]);
  const otherRoster = useMemo(() => roster.filter(agent => !piRoleOf(agent.type)), [roster]);
  async function runControl(action: 'continue' | 'stop' | 'restart' | 'cleanup') {
    if (action === 'cleanup' && !window.confirm('Удаляются worktree, локальная и удалённая ветка и журналы; необъединённые коммиты будут потеряны.')) return;
    setContinuing(true);
    try {
      const result = await piControl(task.id, action, pi.checkpoint);
      notify(action === 'stop'
        ? piStopMessage(result.status)
        : action === 'continue' ? 'Этап продолжен'
        : action === 'restart' ? 'Этап перезапущен'
        : workerHealth?.pi_worker_online === false
          ? 'Очистка worktree запрошена; будет выполнена при подключении Pi Worker'
          : 'Очистка worktree запрошена');
      reload();
    } catch (error) { notify(error instanceof Error ? error.message : String(error), 'error'); }
    finally { setContinuing(false); }
  }
  return <div className="grid min-h-0 flex-1 lg:grid-cols-[minmax(0,7fr)_minmax(330px,3fr)]">
    <div className="flex min-h-0 flex-col border-r border-slate-800">
      <div className="flex flex-wrap items-center gap-2 border-b border-slate-800 px-4 py-2">
        <div role="status" className="min-w-0 flex-1"><strong className="text-sm">Pi v2 · {status}</strong>{pi.sha && <span className="ml-2 font-mono text-[10px] text-slate-500">{pi.sha}</span>}</div>
        <div className="flex items-center gap-1" role="tablist" aria-label="Этапы Pi v2">
          <button role="tab" aria-selected={tab === 'documentation'} onClick={() => setTab('documentation')} className={`rounded-lg px-3 py-1.5 text-xs transition ${tab === 'documentation' ? 'bg-indigo-500/15 text-indigo-300' : 'text-slate-500 hover:bg-slate-800'}`}>Документация</button>
          <button role="tab" aria-selected={tab === 'implementation'} onClick={() => setTab('implementation')} className={`rounded-lg px-3 py-1.5 text-xs transition ${tab === 'implementation' ? 'bg-indigo-500/15 text-indigo-300' : 'text-slate-500 hover:bg-slate-800'}`}>Реализация</button>
        </div>
        <span className="text-xs text-slate-400">PR: {prStatus}</span>
        {task.pr_url && <a className="text-xs text-indigo-400" href={task.pr_url} target="_blank" rel="noreferrer">Открыть PR</a>}
        {pi.cleanup_pending && <span className="text-xs text-amber-400" role="status">Очистка worktree ожидается</span>}
        {pi.cleanup_error && <span className="max-w-72 text-xs text-rose-400" title={pi.cleanup_error}>{pi.cleanup_error}</span>}
        {pi.worktree_cleaned && <span className="text-xs text-emerald-400">Worktree очищен</span>}
        {pi.controls && <div className="flex items-center gap-1" role="group" aria-label="Управление этапом">
          <button className="btn !px-2 !py-1 text-[11px]" disabled={!pi.controls.cleanup?.enabled || continuing} title={pi.controls.cleanup?.reason ?? undefined} onClick={() => runControl('cleanup')}>Очистить worktree</button>
          <button className="btn !px-2 !py-1 text-[11px]" disabled={!pi.controls.continue.enabled || continuing} title={pi.controls.continue.reason ?? undefined} onClick={() => runControl('continue')}>{piContinueLabel(pi.controls.continue)}</button>
          <button className="btn !px-2 !py-1 text-[11px]" disabled={!pi.controls.restart.enabled || continuing} title={pi.controls.restart.reason ?? undefined} onClick={() => runControl('restart')}>Перезапустить</button>
          <button className="btn !px-2 !py-1 text-[11px]" disabled={!pi.controls.stop.enabled || continuing} title={pi.controls.stop.reason ?? undefined} onClick={() => runControl('stop')}>Остановить</button>
        </div>}
      </div>
      {pi.phase === 'dispatch' && workerHealth?.pi_worker_online === false && <section aria-label="Pi Worker отключён" className="border-b border-amber-700/60 bg-amber-950/30 px-4 py-3">
        <div className="flex items-center gap-2 text-xs font-semibold text-amber-200"><CircleAlert size={15} className="shrink-0" aria-hidden="true"/><span>Pi Worker отключён: назначение будет отправлено автоматически при его подключении.</span></div>
      </section>}
      {pi.phase === 'dispatch' && pi.dispatch_error && <p className="border-b border-rose-900/60 bg-rose-950/30 px-4 py-2 text-xs text-rose-200" role="status">{pi.dispatch_error}</p>}
      {held && <PiStopReason reason={task.hold_reason}/>}
      {piReconcileVisible(pi) && <PiReconcileWorker task={task} pi={pi} reload={reload} notify={notify} workerOnline={workerHealth?.pi_worker_online}/>}
      <div className="scrollbar min-h-0 flex-1 overflow-y-auto">
        <PiV2Tree runsByRole={runsByRole} rosterByRole={rosterByRole} root={root} active={activeSource} runId={pi.run_id} source={source} model={rootModel}/>
        <section className="border-t border-slate-800">
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 pb-1 pt-3">
            <h2 className="text-[10px] uppercase tracking-widest text-indigo-400">История запусков · {source === 'server' ? 'Server' : 'Unity Worker'}</h2>
            {otherRoster.length > 0 && <span className="text-[10px] text-slate-500">Другие активные: {otherRoster.map(agent => agent.type || agent.id).join(', ')}</span>}
          </div>
          <PiRunHistory runs={sourceRuns} roots={sourceRoots} roster={roster} active={activeSource} runId={pi.run_id} source={source}/>
        </section>
      </div>
    </div>
    <aside className="scrollbar min-h-0 overflow-y-auto bg-[#0d1524] p-5">
      <TaskDescription task={task}/>
      <PiQuestions pi={pi}/>
    </aside>
  </div>;
}

export default function Graph({ task, tasks, agents, reload, selectTask, notify, workerHealth }: { workerHealth?: WorkerHealth | null; task: Task; tasks: Task[]; agents: Agent[]; reload: () => void; selectTask: (id: number) => void; notify: (message: string, kind?: 'success' | 'error') => void }) {
  const [selectedStage, setSelectedStage] = useState(Math.min(Math.max(task.current_stage, 1), 5));
  const [selectedEdge, setSelectedEdge] = useState('');
  const [revisionEdge, setRevisionEdge] = useState<{ source: number; target: number } | null>(null);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('description');
  useEffect(() => {
    setSelectedStage(Math.min(Math.max(task.current_stage, 1), 5));
    setSelectedEdge('');
    setRevisionEdge(null);
    setInspectorTab('description');
  }, [task.id]);
  const [startingPi, setStartingPi] = useState(false);
  async function startPi() {
    setStartingPi(true);
    try { await api(`/tasks/${task.id}/pi/start`, { method: 'POST' }); reload(); }
    catch (error) { notify(String(error), 'error'); }
    finally { setStartingPi(false); }
  }
  const runs = task.runs || [];
  const nodes: StageGraphNode[] = useMemo(() => titles.map((title, index) => {
    const stage = index + 1;
    const stageRuns = runs.filter(r => r.stage === stage);
    const latestRun = stageRuns.at(-1);
    const agent = agents.find(a => a.id === task.stage_agents[stage]);
    const config = latestRun?.cli_used ? { cli: latestRun.cli_used, model: latestRun.model_used } : agent?.primary_config;
    const model = stage < 5 && config
      ? config.model?.trim() || (config.cli === 'custom' ? 'не указана' : `по умолчанию (${config.cli})`)
      : undefined;
    const currentStage = task.status === 'blocked_main' && task.current_stage === 0 ? 1 : task.current_stage;
    const status = stage === currentStage ? task.status : stage < currentStage ? 'done' : '';
    return { id: String(stage), type: 'stage', selected: stage === selectedStage, position: { x: index * 244, y: index * 204 }, data: { title, env: envs[index], agent, model, status, attempts: stageRuns.length, usage: stageRuns.length ? sumUsage(stageRuns) : null, fallback: latestRun?.is_fallback ?? false, human: stage === 5 } };
  }), [task, runs, agents, selectedStage]);
  const latest = (stage: number) => runs.filter(r => r.stage === stage && r.status === 'completed').at(-1);
  const openArtifactEdge = useCallback((id: string, source: number, target: number) => {
    setSelectedStage(source);
    setSelectedEdge(id);
    setRevisionEdge({ source, target });
  }, []);
  const edges: Edge[] = useMemo(() => {
    const result: Edge[] = [];
    for (let i = 1; i <= 4; i++) {
      const docRun = latest(i);
      let label = ['Тех. документация', 'Дока утверждена', 'Git Diff + Отчёт', `Ветка ${task.branch_name}`][i - 1];
      if (docRun) label += ` • ${fmtTokens(spentTokens(docRun))} tok`;
      const color = task.current_stage > i ? '#6574ee' : '#52617d';
      result.push({ id: `${i}-${i + 1}`, type: 'artifact', data: { onOpen: () => openArtifactEdge(`${i}-${i + 1}`, i, i + 1) }, selected: selectedEdge === `${i}-${i + 1}`, source: String(i), target: String(i + 1), sourceHandle: 'forward-source', targetHandle: 'forward-target', label, animated: task.current_stage === i + 1 && task.status === 'running', style: { stroke: color }, markerEnd: { type: MarkerType.ArrowClosed, color } });
    }
    const reviews2 = runs.filter(r => r.stage === 2 && r.status === 'completed');
    const reviews4 = runs.filter(r => r.stage === 4 && r.status === 'completed');
    if (task.current_stage === 1 && reviews2.length) result.push({ id: 'return-doc', type: 'artifact', data: { onOpen: () => openArtifactEdge('return-doc', 2, 1) }, selected: selectedEdge === 'return-doc', source: '2', target: '1', sourceHandle: 'return-source', targetHandle: 'return-target', label: `Правки по доке ×${reviews2.length}`, style: { stroke: '#e66f87' }, markerEnd: { type: MarkerType.ArrowClosed, color: '#e66f87' } });
    if (task.current_stage === 3 && reviews4.length) result.push({ id: 'return-code', type: 'artifact', data: { onOpen: () => openArtifactEdge('return-code', 4, 3) }, selected: selectedEdge === 'return-code', source: '4', target: '3', sourceHandle: 'return-source', targetHandle: 'return-target', label: `Правки по коду ×${reviews4.length}`, style: { stroke: '#e66f87' }, markerEnd: { type: MarkerType.ArrowClosed, color: '#e66f87' } });
    return result;
  }, [task, runs, selectedEdge, openArtifactEdge]);
  return <main className="flex h-[calc(100vh-65px)] flex-col">
    <header className="flex items-center justify-between border-b border-slate-800 bg-slate-950/40 px-5 py-3"><div className="flex items-center gap-3"><GitPullRequest size={18} className="text-indigo-400"/><select className="!w-auto min-w-64 !border-0 !bg-transparent !py-1 text-sm font-medium" value={task.id} onChange={e => selectTask(Number(e.target.value))}>{tasks.map(t => <option key={t.id} value={t.id}>#{t.id} {t.title}</option>)}</select></div><div className="flex flex-wrap items-center justify-end gap-2">{(task.execution_mode === 'pi' || task.pi_available) && <WorkerStatus mode="pi" online={workerHealth?.pi_worker_online}/>}{task.pi_available && <button disabled={startingPi} onClick={startPi}>Запустить через Pi</button>}{!task.pi && <TokenUsage usage={task}/>}{!task.pi && !!task.token_budget_effective && <span className="badge badge-orange">Бюджет {fmtTokens(task.token_budget_effective)}</span>}</div></header>
    {task.pi ? (task.pi.route_version ?? 1) >= 2 ? <PiV2Graph task={task} pi={task.pi} reload={reload} notify={notify} workerHealth={workerHealth}/> : <PiGraph task={task} pi={task.pi} reload={reload} notify={notify}/> : <div className="grid min-h-0 flex-1 lg:grid-cols-[minmax(0,7fr)_minmax(330px,3fr)]">
      <div className="relative min-h-[400px] border-r border-slate-800"><ReactFlow key={task.id} nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} fitView minZoom={.25} maxZoom={1.5} nodesDraggable={false} nodesConnectable={false} onNodeClick={(_, node) => { setSelectedStage(Number(node.id)); setSelectedEdge(''); setInspectorTab('stage'); }} onEdgeClick={(_, edge) => openArtifactEdge(edge.id, Number(edge.source), Number(edge.target))} colorMode="dark"><Background color="#1c2940" gap={24}/><Controls/></ReactFlow></div>
      <aside className="scrollbar min-h-0 overflow-y-auto bg-[#0d1524]"><Inspector key={task.id} task={task} stage={selectedStage} tab={inspectorTab} onTabChange={setInspectorTab} reload={reload} notify={notify}/></aside>
    </div>}
    {!task.pi && revisionEdge && <RevisionWindow task={task} source={revisionEdge.source} target={revisionEdge.target} onClose={() => setRevisionEdge(null)}/>}
  </main>;
}
