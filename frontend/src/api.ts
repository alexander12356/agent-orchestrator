import type { Task, TokenUsage } from './types';

const base = '/api';

export const canStartPipeline = (task: Task) =>
  !task.merged_to_main && ['open', 'stage_ready', 'needs_human', 'error'].includes(task.status);

export const canPausePipeline = (task: Task) =>
  ['queued', 'running', 'waiting_worker'].includes(task.status);

export type PiControlAction = 'continue' | 'stop' | 'restart' | 'cleanup';
export const piControl = (taskId: number, action: PiControlAction, checkpoint?: string | null) =>
  api<{ action: string; status: string }>(`/tasks/${taskId}/pi/control`, {
    method: 'POST',
    body: JSON.stringify({ action, checkpoint }),
  });

export const piResume = (taskId: number, body: { run_id?: string | null; confirmed_sha?: string; retry_worker?: boolean }) =>
  api<{ ok: boolean }>(`/tasks/${taskId}/pi/resume`, { method: 'POST', body: JSON.stringify(body) });

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(base + path, { ...options, headers: { 'Content-Type': 'application/json', ...options?.headers } });
  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    try { message = (await response.json()).detail || message; } catch { /* non-json response */ }
    throw new Error(message);
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}

export const spentTokens = (run: { input_tokens?: number; output_tokens?: number; cache_tokens?: number }) => (run.input_tokens || 0) + (run.output_tokens || 0) + (run.cache_tokens || 0);
export const sumUsage = (runs: TokenUsage[]): TokenUsage => ({
  input_tokens: runs.reduce((sum, run) => sum + (run.input_tokens || 0), 0),
  cache_tokens: runs.reduce((sum, run) => sum + (run.cache_tokens || 0), 0),
  output_tokens: runs.reduce((sum, run) => sum + (run.output_tokens || 0), 0),
  usage_partial: runs.some(run => run.usage_partial || run.tokens_estimated),
});
export const fmtTokens = (n: number) => n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n || 0);
export const stageName = (stage: number, status?: string) => status === 'open' ? 'Open' : status === 'waiting_answer' ? '1.5. Ожидает ответа по ТЗ' : status === 'needs_human' ? `Нужен человек (этап ${stage})` : ['Ожидает влития в main', 'Тех. документация', 'Ревью документации', 'Реализация', 'Ревью реализации', 'Готово к PR', 'Завершено'][stage];
