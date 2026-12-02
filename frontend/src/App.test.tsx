import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import App from './App';
import { Task } from './types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each([[false, true], [true, false]])('shows independent legacy (%s) and Pi (%s) status in the header and selected Pi graph', async (legacy, pi) => {
  const task: Task = {
    id: 1, title: 'Pi task', status: 'pi_waiting_worker', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'task-1', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
    pi: { phase: 'dispatch', server_agents: [], worker_agents: [] },
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const data: Record<string, unknown> = {
      '/api/tasks': [task], '/api/tasks/1': task, '/api/agents': [],
      '/api/health': { worker_online: legacy, pi_worker_online: pi },
    };
    if (!(url in data)) throw new Error(`Unexpected request: ${url}`);
    return { ok: true, json: async () => data[url] };
  }));
  render(<App/>);
  const header = within(screen.getByRole('navigation', { name: 'Основная навигация' }));
  const piStatus = `Pi Unity Worker · ${pi ? 'Online' : 'Offline'}`;
  expect(await header.findByText(piStatus)).toBeInTheDocument();
  expect(header.getByText(`Legacy Unity Worker · ${legacy ? 'Online' : 'Offline'}`)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: task.title }));
  const graph = within(await screen.findByRole('main'));
  expect(graph.getByText(piStatus)).toBeInTheDocument();
  expect(graph.queryByText(/Legacy Unity Worker/)).not.toBeInTheDocument();
});

it('keeps a 409 toast visible for 6s even if a success arrives', async () => {
  const task: Task = {
    id: 82, title: 'Dirty worktree', status: 'needs_human', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-82', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
    pi: {
      phase: 'operator', route_version: 2, held_from: 'submitted', run_id: 'a'.repeat(32),
      server_agents: [], worker_agents: [], worker_failure_reason: 'unknown',
    },
  };
  const calls: string[] = [];
  let resumes = 0;
  vi.stubGlobal('confirm', () => true);
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    calls.push(url);
    if (url.includes('/pi/resume')) {
      resumes += 1;
      if (resumes === 1) return { ok: false, status: 409, statusText: 'Conflict', json: async () => ({ detail: 'Worker operation has not settled' }) };
      return { ok: true, status: 202, json: async () => ({ ok: true }) };
    }
    const data: Record<string, unknown> = {
      '/api/tasks': [task], '/api/tasks/82': task, '/api/agents': [],
      '/api/health': { worker_online: true, pi_worker_online: true },
    };
    if (!(url in data)) throw new Error(`Unexpected request: ${url}`);
    return { ok: true, json: async () => data[url] };
  }));
  render(<App/>);
  fireEvent.click(await screen.findByRole('button', { name: task.title }));
  await screen.findByRole('region', { name: 'Сверка результата Unity Worker' });
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const before = calls.filter(url => url === '/api/tasks').length;
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Повторить воркера' }));
  });
  const alert = screen.getByRole('alert');
  expect(alert).toHaveTextContent('Повторить воркера: Worker operation has not settled');
  expect(alert.className).toMatch(/rose/);
  expect(calls.filter(url => url === '/api/tasks').length).toBeGreaterThan(before);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Повторить воркера' })); });
  expect(screen.getByRole('alert')).toHaveTextContent('Повторить воркера: Worker operation has not settled');
  expect(screen.queryByText('Воркер поставлен в очередь')).not.toBeInTheDocument();
  await act(async () => { vi.advanceTimersByTime(3500); });
  expect(screen.getByRole('alert')).toHaveTextContent('Worker operation has not settled');
  await act(async () => { vi.advanceTimersByTime(2500); });
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
