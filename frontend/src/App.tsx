import { CheckCircle2, LayoutList, Settings2, Share2, XCircle } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from './api';
import Graph from './Graph';
import Settings from './Settings';
import Tasks from './Tasks';
import WorkerStatus from './WorkerStatus';
import { Agent, Task, WorkerHealth } from './types';

export default function App() {
  const [tab, setTab] = useState<'tasks' | 'graph' | 'settings'>('tasks');
  const [tasks, setTasks] = useState<Task[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [selected, setSelected] = useState<Task | null>(null);
  const [health, setHealth] = useState<WorkerHealth | null>(null);
  const [toast, setToast] = useState<{ message: string; kind: 'success' | 'error' } | null>(null);
  const toastTimer = useRef<number | null>(null);
  const toastKind = useRef<'success' | 'error' | null>(null);
  const notify = useCallback((message: string, kind: 'success' | 'error' = 'success') => {
    if (toastKind.current === 'error' && kind === 'success') return;
    toastKind.current = kind;
    setToast({ message, kind });
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => {
      toastKind.current = null;
      setToast(null);
    }, kind === 'error' ? 6000 : 3500);
  }, []);
  const reload = useCallback(async () => {
    try {
      const [nextTasks, nextAgents, nextHealth] = await Promise.all([api<Task[]>('/tasks'), api<Agent[]>('/agents'), api<WorkerHealth>('/health')]);
      setTasks(nextTasks); setAgents(nextAgents); setHealth(nextHealth);
      if (selectedId) {
        const detail = await api<Task>(`/tasks/${selectedId}`); setSelected(detail);
      }
    } catch (e) { console.error(e); }
  }, [selectedId]);
  useEffect(() => { reload(); const timer = window.setInterval(reload, 2500); return () => window.clearInterval(timer); }, [reload]);
  const openTask = (id: number) => { setSelectedId(id); setTab('graph'); };
  return <div className="min-h-screen">
    <nav aria-label="Основная навигация" className="sticky top-0 z-40 flex h-[65px] items-center justify-between border-b border-slate-800 bg-[#0b1120e8] px-6 backdrop-blur-xl">
      <div className="flex items-center gap-7">
        <div className="flex items-center gap-2 font-semibold tracking-tight" title="Meku Agent Ops">
          <span className="size-9 shrink-0 overflow-hidden rounded-lg bg-indigo-950">
            <img src="/mao-mascot.png" alt="" width={36} height={36} className="size-full origin-[48%_17%] scale-[1.65]"/>
          </span>
          <span>MAO</span>
        </div>
        <div className="flex gap-1">{[['tasks', 'Задачи', LayoutList], ['graph', 'Граф задачи', Share2], ['settings', 'Настройки', Settings2]].map(([id, title, Icon]) => <button key={id as string} disabled={id === 'graph' && !selected} onClick={() => setTab(id as typeof tab)} className={`flex items-center gap-2 rounded-lg px-3 py-2 text-xs transition ${tab === id ? 'bg-indigo-500/15 text-indigo-300' : 'text-slate-500 hover:bg-slate-800 hover:text-slate-300'}`}><Icon size={15}/>{title as string}</button>)}</div>
      </div>
      <div className="flex flex-wrap justify-end gap-x-4 gap-y-1">
        <WorkerStatus mode="legacy" online={health?.worker_online}/>
        <WorkerStatus mode="pi" online={health?.pi_worker_online}/>
      </div>
    </nav>
    <div hidden={tab !== 'tasks'}><Tasks tasks={tasks} agents={agents} reload={reload} openTask={openTask} onDeleted={id => { if (selectedId === id) { setSelectedId(null); setSelected(null); } reload(); }} notify={notify}/></div>
    {tab === 'settings' && <Settings agents={agents} reload={reload} notify={notify}/>} 
    {tab === 'graph' && (selected ? <Graph workerHealth={health} task={selected} tasks={tasks} agents={agents} reload={reload} selectTask={setSelectedId} notify={notify}/> : <div className="p-10 text-center text-sm text-slate-500">Выберите задачу на вкладке «Задачи»</div>)}
    {toast && <div role={toast.kind === 'error' ? 'alert' : 'status'} className={`fixed bottom-6 right-6 z-[100] flex items-center gap-2 rounded-lg border px-4 py-3 text-xs shadow-2xl ${toast.kind === 'error' ? 'border-rose-800 bg-[#2a1215] text-rose-200' : 'border-emerald-800 bg-[#12251f] text-emerald-200'}`}>{toast.kind === 'error' ? <XCircle size={16}/> : <CheckCircle2 size={16}/>}{toast.message}</div>}
  </div>;
}
