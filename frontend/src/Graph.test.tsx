import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { StageBadge } from './components';
import Graph from './Graph';
import { PiControls, StageRun, Task } from './types';

vi.mock('./Inspector', () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('updates the attempt count for each automated stage from its runs', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 1, title: 'Задача', status: 'running', current_stage: 2,
    description: '', branch_name: 'feat/task-1', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
  };
  const run: StageRun = {
    id: 1, task_id: task.id, stage: 1, attempt: 1, status: 'completed', started_at: task.created_at,
    is_fallback: false, input_tokens: 0, output_tokens: 0, cache_tokens: 0, tokens_estimated: false,
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={{ ...task, runs: [
    run, { ...run, id: 2, stage: 2, status: 'error' },
  ] }}/>);
  const stage = (title: string) => within(screen.getByText(title).closest('.react-flow__node') as HTMLElement);

  expect(stage('Тех. документация').getByText('Попыток: 1')).toBeInTheDocument();
  expect(stage('Ревью документации').getByText('Попыток: 1')).toBeInTheDocument();
  expect(stage('Реализация').getByText('Попыток: 0')).toBeInTheDocument();
  expect(stage('PR · Человек').queryByText(/Попыток/)).toBeNull();

  rerender(<Graph {...props} task={{ ...task, runs: [
    run, { ...run, id: 2, stage: 2, status: 'error' },
    { ...run, id: 3, stage: 2, attempt: 2, status: 'running' },
  ] }}/>);

  expect(stage('Ревью документации').getByText('Попыток: 2')).toBeInTheDocument();
});

it('shows the all-attempt total and token categories on each stage node', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 1, title: 'Задача', status: 'running', current_stage: 2,
    description: '', branch_name: 'feat/task-1', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
  };
  const run: StageRun = {
    id: 1, task_id: task.id, stage: 1, attempt: 1, status: 'completed', started_at: task.created_at,
    is_fallback: false, input_tokens: 100, output_tokens: 10, cache_tokens: 40, tokens_estimated: false,
  };
  render(<Graph task={{ ...task, runs: [run, { ...run, id: 2, stage: 2, input_tokens: 999 }] }} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const stage = within(screen.getByText('Тех. документация').closest('.react-flow__node') as HTMLElement);
  expect(stage.getByText('150')).toBeInTheDocument();
  expect(stage.getByText('Вход 100')).toBeInTheDocument();
  expect(stage.getByText('Кэш 40')).toBeInTheDocument();
  expect(stage.getByText('Выход 10')).toBeInTheDocument();
});

it('shows a question on the task and only on the stage awaiting an answer', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 1, title: 'Задача', status: 'waiting_answer', current_stage: 1,
    description: '', branch_name: 'feat/task-1', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const view = (currentTask: Task) => <>
    <StageBadge task={currentTask}/>
    <Graph {...props} task={currentTask}/>
  </>;
  const { container, rerender } = render(view(task));
  const badge = screen.getByText(/Ожидает ответа по ТЗ/);
  const stage = screen.getByText('Ждёт ответа').closest('.react-flow__node');

  expect(badge.querySelector('.lucide-circle-help')).toBeInTheDocument();
  expect(stage).toHaveAttribute('data-id', '1');
  expect(stage?.querySelector('.lucide-circle-help')).toBeInTheDocument();
  expect(container.querySelectorAll('.lucide-circle-help')).toHaveLength(2);
  expect(container.querySelector('.lucide-loader-circle')).not.toBeInTheDocument();

  rerender(view({ ...task, status: 'running', current_stage: 2 }));

  expect(container.querySelector('.lucide-circle-help')).not.toBeInTheDocument();
  const runningStage = screen.getByText('В работе').closest('.react-flow__node');
  expect(runningStage).toHaveAttribute('data-id', '2');
  expect(runningStage?.querySelector('.lucide-loader-circle')).toHaveClass('motion-safe:animate-spin');
  expect(container.querySelectorAll('.lucide-loader-circle')).toHaveLength(1);
  expect(screen.getByText('Пройден').closest('.react-flow__node')).toHaveAttribute('data-id', '1');

  rerender(view({ ...task, status: 'paused', current_stage: 2 }));

  expect(screen.getByText('На паузе').closest('.react-flow__node')?.querySelector('.lucide-circle-pause')).toBeInTheDocument();
  expect(container.querySelector('.lucide-loader-circle')).not.toBeInTheDocument();

  rerender(view({ ...task, status: 'waiting_pr', current_stage: 5 }));

  expect(screen.getByText('Ожидание merge').closest('.react-flow__node')).toHaveAttribute('data-id', '5');
  expect(container.querySelector('.lucide-loader-circle')).not.toBeInTheDocument();
});

it('shows task-bound Pi status and both rosters, clearing them when the operation ends', () => {
  const task: Task = {
    id: 1, title: 'Pi task', status: 'pi_running', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-1', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-26T00:00:00Z',
    pi: { phase: 'submitted', server_agents: [{ id: 'srv-1', type: 'planner' }],
      worker_agents: [{ id: 'unity-1', type: 'worker', parent_id: 'unity-parent' }] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);
  expect(screen.getByRole('status')).toHaveTextContent('Выполнение на Unity Worker');
  expect(screen.getByText('planner · srv-1')).toBeInTheDocument();
  expect(screen.getByText('worker · unity-1 ← unity-parent')).toBeInTheDocument();
  expect(screen.queryByText('Ревью документации')).not.toBeInTheDocument();
  rerender(<Graph {...props} task={{ ...task, status: 'needs_human', hold_reason: 'Push uncertain',
    pi: { phase: 'operator', server_agents: [], worker_agents: [] } }}/>);
  expect(screen.getByRole('status')).toHaveTextContent('Ожидание оператора');
  expect(screen.queryByText(/srv-1|unity-1/)).not.toBeInTheDocument();
  expect(screen.getAllByText('Нет активных субагентов')).toHaveLength(2);
  expect(screen.queryByRole('button', { name: 'Продолжить сессию' })).not.toBeInTheDocument();
});

it('continues the same Pi session after a usage limit', async () => {
  const task: Task = {
    id: 7, title: 'Pi task', status: 'needs_human', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-7', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    hold_reason: 'Pi usage limit reached during plan',
    pi: { phase: 'operator', resume_session: true, server_agents: [], worker_agents: [] },
  };
  const reload = vi.fn();
  const notify = vi.fn();
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 202 }));
  vi.stubGlobal('fetch', fetchMock);
  render(<Graph task={task} tasks={[task]} agents={[]} reload={reload} selectTask={vi.fn()} notify={notify}/>);
  fireEvent.click(screen.getByRole('button', { name: 'Продолжить сессию' }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith('Сессия Pi продолжена'));
  expect(fetchMock).toHaveBeenCalledWith('/api/tasks/7/pi/resume', expect.objectContaining({ method: 'POST', body: '{}' }));
  expect(notify).toHaveBeenCalledWith('Сессия Pi продолжена');
  expect(reload).toHaveBeenCalled();
});

it('renders Pi v2 stages, PR result and published questions with accepted answers', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 8, title: 'Pi v2 task', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: 'Требования к фиче', branch_name: 'Agent-Orchestrator/task-8', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [{ id: 'srv-1', type: 'planner' }], worker_agents: [],
      questions: ['Which asset?'], answers: [{ questions: ['Which asset?'], answer: 'Use the cabin.' }] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  expect(screen.getByRole('tab', { name: 'Документация' })).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: 'Реализация' })).toBeInTheDocument();
  expect(screen.getByText('PR: Ожидается')).toBeInTheDocument();
  expect(screen.getByText('Требования к фиче')).toBeInTheDocument();
  expect(screen.getByText('Which asset?')).toBeInTheDocument();
  expect(screen.getByText('Use the cabin.')).toBeInTheDocument();
  expect(screen.getByText('Оркестратор')).toBeInTheDocument();
  expect(within(screen.getByRole('treeitem', { name: 'Planner' })).getByText(/srv-1/)).toBeInTheDocument();
});

it('renders Pi v2 subagent history with status, model and metrics', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 10, title: 'Pi v2 metrics', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-10', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [{ id: 'srv-2', type: 'scout' }], worker_agents: [], subagents: [
      { id: 'srv-1', type: 'planner', status: 'completed', model: 'fake/model', thinking: 'high',
        source: 'server', run_id: 'run-1', child_id: 'srv-1',
        usage: { input: 10, output: 2, cache_read: 3, cache_write: 1, total_tokens: 16, source: 'terminal' } },
      { id: 'srv-2', type: 'scout', status: 'running', parent_id: 'srv-1',
        source: 'server', run_id: 'run-1', child_id: 'srv-2',
        usage: { input: 5, output: 1, cache_read: 0, cache_write: 0, total_tokens: 6, source: 'messages' } },
    ] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const planner = screen.getByRole('treeitem', { name: 'Planner' });
  const scout = screen.getByRole('treeitem', { name: 'Scout' });
  expect(within(planner).getByText('Завершён')).toBeInTheDocument();
  expect(within(planner).getByText('Модель: fake/model · high')).toBeInTheDocument();
  expect(within(planner).getByText(/16 tok · Вход 10 · Выход 2 · Кэш 3\/1/)).toBeInTheDocument();
  expect(within(scout).getByText('Выполняется')).toBeInTheDocument();
  expect(within(scout).getByText(/≥ 6 tok · Вход 5 · Выход 1 · Кэш 0\/0/)).toBeInTheDocument();
  expect(within(screen.getByRole('list')).getAllByText(/run-1/).length).toBeGreaterThan(0);
});

it('keeps one stable card per Pi v2 role and animates only the running role', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 11, title: 'Pi v2 stable tree', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-11', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [{ id: 'p2', type: 'planner' }], worker_agents: [], subagents: [
      { id: 'p1', type: 'planner', status: 'completed', source: 'server', run_id: 'run-1',
        usage: { input: 1, output: 1, cache_read: 0, cache_write: 0, total_tokens: 2 } },
      { id: 'p2', type: 'planner', status: 'running', source: 'server', run_id: 'run-2',
        usage: { input: 3, output: 1, cache_read: 0, cache_write: 0, total_tokens: 4 } },
    ] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  expect(screen.getAllByRole('treeitem')).toHaveLength(6);
  const planner = screen.getByRole('treeitem', { name: 'Planner' });
  const scout = screen.getByRole('treeitem', { name: 'Scout' });
  expect(within(planner).getByText(/Запусков:\s*2/)).toBeInTheDocument();
  expect(planner.querySelector('.motion-safe\\:animate-spin')).toBeInTheDocument();
  expect(planner.querySelector('.motion-safe\\:animate-ping')).toBeInTheDocument();
  expect(scout.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
});

it('filters Pi v2 telemetry by source while keeping one card per role', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 12, title: 'Pi v2 source filter', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-12', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], subagents: [
      { id: 'srv', type: 'planner', status: 'completed', source: 'server', run_id: 'run-srv',
        usage: { input: 2, output: 1, cache_read: 0, cache_write: 0, total_tokens: 3 } },
      { id: 'wk', type: 'worker', status: 'running', source: 'worker', run_id: 'run-wk',
        usage: { input: 4, output: 1, cache_read: 0, cache_write: 0, total_tokens: 5 } },
    ] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);

  const planner = screen.getByRole('treeitem', { name: 'Planner' });
  const worker = screen.getByRole('treeitem', { name: 'Worker' });
  expect(within(planner).getByText('Завершён')).toBeInTheDocument();
  expect(within(worker).getByText('Ожидает')).toBeInTheDocument();

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, phase: 'submitted', worker_agents: [{ id: 'wk', type: 'worker' }] } }}/>);
  expect(within(screen.getByRole('treeitem', { name: 'Planner' })).getByText('Ожидает')).toBeInTheDocument();
  expect(within(screen.getByRole('treeitem', { name: 'Worker' })).getByText('Выполняется')).toBeInTheDocument();
});

it('renders Pi v2 root own status, model, thinking and tokens', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 13, title: 'Pi v2 root', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-13', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], roots: [
      { status: 'completed', model: 'fake/model', thinking: 'high', source: 'server', run_id: 'root-run',
        usage: { input: 30, output: 5, cache_read: 4, cache_write: 3, total_tokens: 42, source: 'terminal' } },
    ] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const root = screen.getByRole('treeitem', { name: 'Оркестратор' });
  expect(within(root).getByText('Завершён')).toBeInTheDocument();
  expect(within(root).getByText('Модель: fake/model · high')).toBeInTheDocument();
  expect(within(root).getByText(/42 tok · Вход 30 · Выход 5 · Кэш 4\/3/)).toBeInTheDocument();
});

it('animates only the running root of the active lifecycle and keeps history static', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 14, title: 'Pi v2 root running', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-14', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], roots: [
      { status: 'running', model: 'fake/model', thinking: 'medium', source: 'server', run_id: 'root-run',
        usage: { input: 10, output: 2, cache_read: 3, cache_write: 1, total_tokens: 16, source: 'messages' } },
    ] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);

  const running = screen.getByRole('treeitem', { name: 'Оркестратор' });
  expect(running.querySelector('.motion-safe\\:animate-spin')).toBeInTheDocument();
  expect(running.querySelector('.motion-safe\\:animate-ping')).toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, phase: 'operator' } }}/>);
  const settled = screen.getByRole('treeitem', { name: 'Оркестратор' });
  expect(settled.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
  expect(settled.querySelector('.motion-safe\\:animate-ping')).not.toBeInTheDocument();
  expect(within(settled).getByText('Статус не подтверждён')).toBeInTheDocument();
});

it('filters Pi v2 root history by source', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 15, title: 'Pi v2 root source', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-15', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], roots: [
      { status: 'completed', model: 'server/model', source: 'server', run_id: 'root-srv',
        usage: { input: 1, output: 1, cache_read: 0, cache_write: 0, total_tokens: 2, source: 'terminal' } },
      { status: 'failed', model: 'worker/model', source: 'worker', run_id: 'root-wk',
        usage: { input: 2, output: 1, cache_read: 0, cache_write: 0, total_tokens: 3, source: 'terminal' } },
    ] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const history = screen.getByRole('list');
  expect(within(history).getByText('Оркестратор')).toBeInTheDocument();
  expect(within(history).getByText(/root-srv/)).toBeInTheDocument();
  expect(within(history).queryByText(/root-wk/)).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  expect(within(screen.getByRole('list')).getByText(/root-wk/)).toBeInTheDocument();
  expect(within(screen.getByRole('list')).queryByText(/root-srv/)).not.toBeInTheDocument();
});

it('does not animate a persisted running subagent when the task is held by the operator', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const runId = '66d8368c4c3a4a1f9a2e5c7d8b9e0f12';
  const task: Task = {
    id: 82, title: 'Pi v2 operator', status: 'needs_human', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-82', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'operator', route_version: 2, run_id: runId, server_agents: [], worker_agents: [], subagents: [
      { id: 'sc-1', type: 'scout', status: 'running', source: 'server', run_id: 'server-run',
        usage: { input: 2, output: 1, cache_read: 0, cache_write: 0, total_tokens: 3 } },
      { id: 'wk-1', type: 'worker', status: 'running', source: 'worker', run_id: runId, model: 'fake/model', thinking: 'high',
        usage: { input: 7, output: 3, cache_read: 1, cache_write: 0, total_tokens: 11, source: 'messages' } },
    ] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const scout = screen.getByRole('treeitem', { name: 'Scout' });
  expect(within(scout).getByText('Статус не подтверждён')).toBeInTheDocument();
  expect(scout.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
  expect(scout.querySelector('.motion-safe\\:animate-ping')).not.toBeInTheDocument();
  expect(within(scout).getByText(/3 tok · Вход 2 · Выход 1 · Кэш 0\/0/)).toBeInTheDocument();

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  const worker = screen.getByRole('treeitem', { name: 'Worker' });
  expect(within(worker).getByText('Статус не подтверждён')).toBeInTheDocument();
  expect(worker.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
  expect(worker.querySelector('.motion-safe\\:animate-ping')).not.toBeInTheDocument();
  expect(within(worker).getByText('Модель: fake/model · high')).toBeInTheDocument();
  expect(within(worker).getByText(/≥ 11 tok · Вход 7 · Выход 3 · Кэш 1\/0/)).toBeInTheDocument();

  const history = screen.getByRole('list');
  expect(within(history).queryByText('Выполняется')).not.toBeInTheDocument();
  expect(within(history).getByText('Статус не подтверждён')).toBeInTheDocument();
  expect(within(history).getByText(/11 tok · Вход 7 · Выход 3/)).toBeInTheDocument();
});

it('animates a role only for a live roster entry of the current attempt', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const runId = 'live-run';
  const task: Task = {
    id: 16, title: 'Pi v2 live', status: 'pi_running', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-16', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'submitted', route_version: 2, run_id: runId, server_agents: [], worker_agents: [{ id: 'wk-1', type: 'worker' }], subagents: [
      { id: 'wk-1', type: 'worker', status: 'running', source: 'worker', run_id: runId, model: 'fake/model', thinking: 'medium',
        usage: { input: 4, output: 1, cache_read: 0, cache_write: 0, total_tokens: 5, source: 'messages' } },
      { id: 'wk-0', type: 'worker', status: 'running', source: 'worker', run_id: 'stale-run',
        usage: { input: 9, output: 4, cache_read: 0, cache_write: 0, total_tokens: 13, source: 'terminal' } },
    ] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);
  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));

  const worker = screen.getByRole('treeitem', { name: 'Worker' });
  expect(within(worker).getByText('Выполняется')).toBeInTheDocument();
  expect(worker.querySelector('.motion-safe\\:animate-spin')).toBeInTheDocument();
  expect(worker.querySelector('.motion-safe\\:animate-ping')).toBeInTheDocument();
  expect(within(worker).getByText(/Запусков:\s*2/)).toBeInTheDocument();
  expect(within(worker).getByText(/18 tok · Вход 13 · Выход 5 · Кэш 0\/0/)).toBeInTheDocument();
  expect(within(screen.getByRole('list')).getAllByText('Выполняется')).toHaveLength(1);

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, worker_agents: [{ id: 'wk-0', type: 'worker' }] } }}/>);
  const staleOnly = screen.getByRole('treeitem', { name: 'Worker' });
  expect(staleOnly.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
  expect(staleOnly.querySelector('.motion-safe\\:animate-ping')).not.toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, worker_agents: [] } }}/>);
  const offline = screen.getByRole('treeitem', { name: 'Worker' });
  expect(within(offline).getByText('Статус не подтверждён')).toBeInTheDocument();
  expect(offline.querySelector('.motion-safe\\:animate-spin')).not.toBeInTheDocument();
  expect(offline.querySelector('.motion-safe\\:animate-ping')).not.toBeInTheDocument();
});

it('scopes Pi v2 child identity by source and keeps orphans visible', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 9, title: 'Pi v2 roster', status: 'pi_running', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-9', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: { phase: 'submitted', route_version: 2,
      server_agents: [{ id: 'same', type: 'planner' }],
      worker_agents: [{ id: 'same', type: 'worker', parent_id: 'missing-parent' }] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);

  expect(screen.getByRole('treeitem', { name: 'Planner' })).toBeInTheDocument();
  expect(screen.getByRole('treeitem', { name: 'Worker' })).toBeInTheDocument();
  expect(within(screen.getByRole('treeitem', { name: 'Planner' })).getByText(/Живые: same/)).toBeInTheDocument();

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  expect(within(screen.getByRole('treeitem', { name: 'Worker' })).getByText(/same ← missing-parent/)).toBeInTheDocument();
  expect(within(screen.getByRole('treeitem', { name: 'Planner' })).queryByText(/Живые:/)).not.toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, worker_agents: [] } }}/>);
  expect(within(screen.getByRole('treeitem', { name: 'Worker' })).getByText('Ожидает')).toBeInTheDocument();
  expect(within(screen.getByRole('treeitem', { name: 'Worker' })).queryByText(/Живые:/)).not.toBeInTheDocument();
});

it('shows Pi v2 stage controls with honest disabled reasons', () => {
  const task: Task = {
    id: 12, title: 'Pi v2 control', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-12', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: {
      phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], checkpoint: 'cp-1',
      controls: {
        stop: { enabled: true, kind: 'deferred', reason: 'Planning will stop at the next safe boundary' },
        continue: { enabled: false, kind: null, reason: 'Continue is not available for this phase' },
        restart: { enabled: false, kind: null, reason: 'Restart is not available for this phase' },
        cleanup: { enabled: false, kind: null, reason: 'Очистка недоступна для этой фазы' },
      },
      stopping: false,
    },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const stop = screen.getByRole('button', { name: 'Остановить' });
  expect(stop).toBeEnabled();
  expect(stop).toHaveAttribute('title', 'Planning will stop at the next safe boundary');
  expect(screen.getByRole('button', { name: 'Продолжить' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Перезапустить' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Продолжить' })).toHaveAttribute('title', 'Continue is not available for this phase');
  expect(screen.getByRole('button', { name: 'Очистить worktree' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Очистить worktree' })).toHaveAttribute('title', 'Очистка недоступна для этой фазы');
});

it('offers resume from saved files for a verified Unity timeout checkpoint', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 21, title: 'Pi v2 timeout resume', status: 'needs_human', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-21', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-12-01T00:00:00Z',
    hold_reason: 'Unity Pi timed out with a confirmed checkpoint (timeout); Continue resumes it once',
    pi: {
      phase: 'operator', route_version: 2, run_id: 'run-timeout', checkpoint: 'cp-timeout',
      server_agents: [], worker_agents: [], stopping: false,
      controls: {
        stop: { enabled: false, kind: null, reason: 'Stop is not available for this phase' },
        // Verified timeout checkpoint kind emitted by _continue_capability; PiControlState in
        // types.ts does not list it yet, so the literal is cast for the fixture.
        continue: { enabled: true, kind: 'worker_timeout_resume' as unknown as PiControls['continue']['kind'], reason: null },
        restart: { enabled: false, kind: null, reason: 'Use Continue to resume the confirmed timeout checkpoint' },
        cleanup: { enabled: false, kind: null, reason: 'Очистка недоступна для этой фазы' },
      },
    },
  };
  const reload = vi.fn();
  const notify = vi.fn();
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ action: 'continue', status: 'resumed' }), { status: 202 }));
  vi.stubGlobal('fetch', fetchMock);
  render(<Graph task={task} tasks={[task]} agents={[]} reload={reload} selectTask={vi.fn()} notify={notify}/>);

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  const resume = screen.getByRole('button', { name: 'Продолжить с сохранённых файлов' });
  expect(resume).toBeEnabled();
  expect(screen.queryByRole('button', { name: 'Продолжить' })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Перезапустить' }))
    .toHaveAttribute('title', 'Use Continue to resume the confirmed timeout checkpoint');
  const reason = screen.getByRole('region', { name: 'Причина остановки' });
  expect(within(reason).getByText('Тайм-аут выполнения')).toBeInTheDocument();

  fireEvent.click(resume);
  await waitFor(() => expect(notify).toHaveBeenCalledWith('Этап продолжен'));
  expect(fetchMock).toHaveBeenCalledWith('/api/tasks/21/pi/control', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ action: 'continue', checkpoint: 'cp-timeout' }),
  }));
  expect(reload).toHaveBeenCalled();
});

it('keeps the generic continue control and the backend explanation for a plain Unity timeout', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 22, title: 'Pi v2 plain timeout', status: 'needs_human', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-22', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-12-01T00:00:00Z',
    hold_reason: 'Unity failed (timeout); reconcile before retrying',
    pi: {
      phase: 'operator', route_version: 2, run_id: 'run-plain', checkpoint: 'cp-plain',
      server_agents: [], worker_agents: [], stopping: false,
      controls: {
        stop: { enabled: false, kind: null, reason: 'Stop is not available for this phase' },
        continue: { enabled: false, kind: null, reason: 'Continue is not available for this phase' },
        restart: { enabled: true, kind: 'replan', reason: null },
        cleanup: { enabled: false, kind: null, reason: 'Очистка недоступна для этой фазы' },
      },
    },
  };
  const reload = vi.fn();
  const notify = vi.fn();
  const fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
  const props = { tasks: [task], agents: [], reload, selectTask: vi.fn(), notify };
  const { rerender } = render(<Graph {...props} task={task}/>);

  fireEvent.click(screen.getByRole('tab', { name: 'Реализация' }));
  expect(screen.queryByRole('button', { name: 'Продолжить с сохранённых файлов' })).not.toBeInTheDocument();
  const plain = screen.getByRole('button', { name: 'Продолжить' });
  expect(plain).toBeDisabled();
  expect(plain).toHaveAttribute('title', 'Continue is not available for this phase');
  fireEvent.click(plain);
  expect(fetchMock).not.toHaveBeenCalled();
  expect(notify).not.toHaveBeenCalled();
  expect(within(screen.getByRole('region', { name: 'Причина остановки' })).getByText('Тайм-аут выполнения')).toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, controls: {
    ...task.pi!.controls!,
    continue: { enabled: true, kind: 'resume', reason: null },
  } } }}/>);
  const generic = screen.getByRole('button', { name: 'Продолжить' });
  expect(generic).toBeEnabled();
  expect(screen.queryByRole('button', { name: 'Продолжить с сохранённых файлов' })).not.toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, pi: { ...task.pi!, controls: {
    ...task.pi!.controls!,
    continue: { enabled: false, kind: 'worker_timeout_resume' as unknown as PiControls['continue']['kind'],
      reason: 'Reconcile the Unity outcome via the operator resume flow' },
  } } }}/>);
  const unverified = screen.getByRole('button', { name: 'Продолжить' });
  expect(unverified).toBeDisabled();
  expect(unverified).toHaveAttribute('title', 'Reconcile the Unity outcome via the operator resume flow');
  expect(screen.queryByRole('button', { name: 'Продолжить с сохранённых файлов' })).not.toBeInTheDocument();
});

it('stops a Pi v2 stage and reloads after the control call', async () => {
  const task: Task = {
    id: 12, title: 'Pi v2 control', status: 'pi_running', current_stage: 1, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-12', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    pi: {
      phase: 'plan', route_version: 2, server_agents: [], worker_agents: [], checkpoint: 'cp-1',
      controls: {
        stop: { enabled: true, kind: 'deferred', reason: 'Planning will stop at the next safe boundary' },
        continue: { enabled: false, kind: null, reason: null },
        restart: { enabled: false, kind: null, reason: null },
        cleanup: { enabled: false, kind: null, reason: 'Очистка недоступна для этой фазы' },
      },
      stopping: false,
    },
  };
  const reload = vi.fn();
  const notify = vi.fn();
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ action: 'stop', status: 'deferred' }), { status: 202 }));
  vi.stubGlobal('fetch', fetchMock);
  render(<Graph task={task} tasks={[task]} agents={[]} reload={reload} selectTask={vi.fn()} notify={notify}/>);

  fireEvent.click(screen.getByRole('button', { name: 'Остановить' }));

  await waitFor(() => expect(notify).toHaveBeenCalledWith('Остановка будет выполнена на безопасной границе'));
  expect(fetchMock).toHaveBeenCalledWith('/api/tasks/12/pi/control', expect.objectContaining({
    method: 'POST',
    body: JSON.stringify({ action: 'stop', checkpoint: 'cp-1' }),
  }));
  expect(reload).toHaveBeenCalled();
});

it('requests Pi worktree cleanup after operator confirmation', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const confirm = vi.fn(() => true);
  vi.stubGlobal('confirm', confirm);
  const task: Task = {
    id: 30, title: 'Pi v2 cleanup', status: 'needs_human', current_stage: 0, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-30', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-12-02T00:00:00Z',
    hold_reason: 'Stopped by operator',
    pi: {
      phase: 'stopped', route_version: 2, server_agents: [], worker_agents: [], checkpoint: 'cp-clean',
      controls: {
        stop: { enabled: false, kind: null, reason: 'Stop is not available for this phase' },
        continue: { enabled: false, kind: null, reason: 'Worktree удалён' },
        restart: { enabled: true, kind: 'replan', reason: null },
        cleanup: { enabled: true, kind: 'immediate', reason: null },
      },
      cleanup_pending: false,
    },
  };
  const reload = vi.fn();
  const notify = vi.fn();
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ action: 'cleanup', status: 'requested' }), { status: 202 }));
  vi.stubGlobal('fetch', fetchMock);
  render(<Graph task={task} tasks={[task]} agents={[]} reload={reload} selectTask={vi.fn()} notify={notify} workerHealth={{ worker_online: true, pi_worker_online: true }}/>);

  const cleanupButton = screen.getByRole('button', { name: 'Очистить worktree' });
  expect(cleanupButton).toBeEnabled();
  fireEvent.click(cleanupButton);
  expect(confirm).toHaveBeenCalledWith('Удаляются worktree, локальная и удалённая ветка и журналы; необъединённые коммиты будут потеряны.');

  await waitFor(() => expect(notify).toHaveBeenCalledWith('Очистка worktree запрошена'));
  expect(fetchMock).toHaveBeenCalledWith('/api/tasks/30/pi/control', expect.objectContaining({
    method: 'POST',
    body: JSON.stringify({ action: 'cleanup', checkpoint: 'cp-clean' }),
  }));
  expect(reload).toHaveBeenCalled();
});

it('tells the operator a Pi cleanup is queued while the worker is offline', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('confirm', vi.fn(() => true));
  const task: Task = {
    id: 31, title: 'Pi v2 cleanup offline', status: 'needs_human', current_stage: 0, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-31', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-12-02T00:00:00Z',
    hold_reason: 'Stopped by operator',
    pi: {
      phase: 'stopped', route_version: 2, server_agents: [], worker_agents: [], checkpoint: 'cp-clean',
      controls: {
        stop: { enabled: false, kind: null, reason: 'Stop is not available for this phase' },
        continue: { enabled: false, kind: null, reason: 'Worktree удалён' },
        restart: { enabled: true, kind: 'replan', reason: null },
        cleanup: { enabled: true, kind: 'immediate', reason: null },
      },
      cleanup_pending: false,
    },
  };
  const notify = vi.fn();
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ action: 'cleanup', status: 'requested' }), { status: 202 }));
  vi.stubGlobal('fetch', fetchMock);
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={notify} workerHealth={{ worker_online: true, pi_worker_online: false }}/>);

  fireEvent.click(screen.getByRole('button', { name: 'Очистить worktree' }));
  await waitFor(() => expect(notify).toHaveBeenCalledWith('Очистка worktree запрошена; будет выполнена при подключении Pi Worker'));
});

it('shows the full Pi cleanup error from the worker', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 32, title: 'Pi v2 cleanup error', status: 'needs_human', current_stage: 0, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-32', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-12-02T00:00:00Z',
    hold_reason: 'Stopped by operator',
    pi: {
      phase: 'stopped', route_version: 2, server_agents: [], worker_agents: [],
      cleanup_error: 'В worktree есть незакоммиченные изменения; очистите вручную на хосте воркера',
    },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  expect(screen.getByText('В worktree есть незакоммиченные изменения; очистите вручную на хосте воркера')).toBeInTheDocument();
});

it('shows the Pi v2 stop reason with a readable Russian label for a known worker failure', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 90, title: 'Pi v2 stop reason', status: 'needs_human', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-90', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    hold_reason: 'Unity failed (timeout); reconcile before retrying',
    pi: { phase: 'operator', route_version: 2, server_agents: [], worker_agents: [] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  const reason = screen.getByRole('region', { name: 'Причина остановки' });
  expect(within(reason).getByText('Причина остановки')).toBeInTheDocument();
  expect(within(reason).getByText('Тайм-аут выполнения')).toBeInTheDocument();
  expect(within(reason).getByText('Unity failed (timeout); reconcile before retrying')).toBeInTheDocument();
});

it('hides a stale Pi v2 stop reason while the stage is running again', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 91, title: 'Pi v2 stale reason', status: 'pi_running', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-91', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    hold_reason: 'Unity failed (timeout); reconcile before retrying',
    pi: { phase: 'plan', route_version: 2, server_agents: [], worker_agents: [] },
  };
  render(<Graph task={task} tasks={[task]} agents={[]} reload={vi.fn()} selectTask={vi.fn()} notify={vi.fn()}/>);

  expect(screen.queryByRole('region', { name: 'Причина остановки' })).not.toBeInTheDocument();
  expect(screen.queryByText('Тайм-аут выполнения')).not.toBeInTheDocument();
});

it('falls back to neutral Pi v2 stop reason labels for unknown or missing reasons', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  const task: Task = {
    id: 92, title: 'Pi v2 stop fallback', status: 'pi_running', current_stage: 3, execution_mode: 'pi',
    description: '', branch_name: 'Agent-Orchestrator/task-92', merged_to_main: false,
    stage_agents: {}, dependencies: [], total_tokens: 0, created_at: '2026-11-30T00:00:00Z',
    hold_reason: 'Unity failed (unknown); reconcile before retrying',
    pi: { phase: 'stopped', route_version: 2, server_agents: [], worker_agents: [] },
  };
  const props = { tasks: [task], agents: [], reload: vi.fn(), selectTask: vi.fn(), notify: vi.fn() };
  const { rerender } = render(<Graph {...props} task={task}/>);

  const stopped = screen.getByRole('region', { name: 'Причина остановки' });
  expect(within(stopped).getByText('Точная причина неизвестна')).toBeInTheDocument();
  expect(within(stopped).getByText('Unity failed (unknown); reconcile before retrying')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Продолжить' })).not.toBeInTheDocument();

  rerender(<Graph {...props} task={{ ...task, hold_reason: null }}/>);
  const missing = screen.getByRole('region', { name: 'Причина остановки' });
  expect(within(missing).getByText('Причина не указана')).toBeInTheDocument();
});
