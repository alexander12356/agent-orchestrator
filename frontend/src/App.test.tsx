import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import App from './App';
import { Task } from './types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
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
