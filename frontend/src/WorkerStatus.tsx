import { Wifi, WifiOff } from 'lucide-react';

export default function WorkerStatus({ mode, online }: { mode: 'legacy' | 'pi'; online?: boolean }) {
  return <span className={`flex items-center gap-2 whitespace-nowrap text-[11px] ${online ? 'text-emerald-400' : 'text-slate-500'}`}>
    {online ? <Wifi size={14} aria-hidden="true"/> : online === false ? <WifiOff size={14} aria-hidden="true"/> : null}
    {mode === 'pi' ? 'Pi Unity Worker' : 'Legacy Unity Worker'} · {online === undefined ? 'Unknown' : online ? 'Online' : 'Offline'}
  </span>;
}
