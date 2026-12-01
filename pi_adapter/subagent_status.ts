// Bridge the documented pi-subagents extension bus to Pi's RPC status records.
//
// The v1 record stays an array of active agents so older adapters keep working.
// The v2 record adds a cumulative, revisioned ledger with only the fields the
// orchestrator is allowed to see: identity, lifecycle, effective model/thinking
// and token spend. Results, errors, session files, prompts and descriptions are
// deliberately not forwarded.
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const v1Key = "orchestrator.subagents.v1";
const v2Key = "orchestrator.subagents.v2";

type Agent = { id: string; type: string; parentAgentId?: string };
type Usage = { input: number; output: number; cacheRead: number; cacheWrite: number; totalTokens: number };
type MessageUsage = { input: number; output: number; cacheRead: number; cacheWrite: number };
type Snapshot = {
  id: string;
  type: string;
  parentAgentId?: string;
  depth?: number;
  status: "running" | "completed" | "failed";
  model?: string;
  thinking?: string;
  requestedThinking?: string;
  startedAt?: number;
  completedAt?: number;
  usage?: Usage;
  usageSource?: "messages" | "terminal";
};

type AgentRecord = {
  id: string;
  type: string;
  parentAgentId?: string;
  depth?: number;
  status: Snapshot["status"];
  model?: string;
  thinking?: string;
  requestedThinking?: string;
  startedAt?: number;
  completedAt?: number;
  messages: MessageUsage;
  terminal?: Usage;
};

function numeric(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function normalizeUsage(value: unknown): Usage | undefined {
  if (typeof value !== "object" || value === null) return undefined;
  const usage = value as Record<string, unknown>;
  const input = usage.input;
  const output = usage.output;
  const cacheRead = usage.cacheRead;
  const cacheWrite = usage.cacheWrite;
  const totalTokens = usage.totalTokens;
  if (!numeric(input) || !numeric(output) || !numeric(cacheRead) || !numeric(cacheWrite) || !numeric(totalTokens)) {
    return undefined;
  }
  return { input, output, cacheRead, cacheWrite, totalTokens };
}

function addUsage(target: MessageUsage, delta: Usage): void {
  target.input += delta.input;
  target.output += delta.output;
  target.cacheRead += delta.cacheRead;
  target.cacheWrite += delta.cacheWrite;
}

function messageToUsage(messages: MessageUsage): Usage | undefined {
  if (messages.input === 0 && messages.output === 0 && messages.cacheRead === 0 && messages.cacheWrite === 0) {
    return undefined;
  }
  return {
    input: messages.input,
    output: messages.output,
    cacheRead: messages.cacheRead,
    cacheWrite: messages.cacheWrite,
    totalTokens: messages.input + messages.output + messages.cacheRead + messages.cacheWrite,
  };
}

export default function (pi: ExtensionAPI) {
  let context: ExtensionContext | undefined;
  let ready = false;
  let revision = 0;
  const active = new Map<string, Agent>();
  const records = new Map<string, AgentRecord>();

  const toSnapshot = (record: AgentRecord): Snapshot => {
    const snapshot: Snapshot = {
      id: record.id,
      type: record.type,
      status: record.status,
    };
    if (record.parentAgentId !== undefined) snapshot.parentAgentId = record.parentAgentId;
    if (record.depth !== undefined) snapshot.depth = record.depth;
    if (record.model !== undefined) snapshot.model = record.model;
    if (record.thinking !== undefined) snapshot.thinking = record.thinking;
    if (record.requestedThinking !== undefined) snapshot.requestedThinking = record.requestedThinking;
    if (record.startedAt !== undefined) snapshot.startedAt = record.startedAt;
    if (record.completedAt !== undefined) snapshot.completedAt = record.completedAt;
    if (record.status === "running") {
      const usage = messageToUsage(record.messages);
      if (usage) {
        snapshot.usage = usage;
        snapshot.usageSource = "messages";
      }
    } else {
      // Terminal events carry the authoritative ownUsage (descendants excluded).
      // Inclusive `usage` is intentionally ignored: summing it across a tree
      // would double-count nested agents. When ownUsage is unavailable, keep the
      // per-message ledger; an unknown total stays absent rather than becoming 0.
      const usage = record.terminal ?? messageToUsage(record.messages);
      if (usage) {
        snapshot.usage = usage;
        snapshot.usageSource = record.terminal ? "terminal" : "messages";
      }
    }
    return snapshot;
  };

  const publish = () => {
    if (!ready || context?.mode !== "rpc") return;
    revision += 1;
    context.ui.setStatus(v1Key, JSON.stringify([...active.values()]));
    context.ui.setStatus(v2Key, JSON.stringify({ revision, agents: [...records.values()].map(toSnapshot) }));
  };

  const ensure = (id: string, type: string, data: Record<string, unknown> | undefined): AgentRecord => {
    let record = records.get(id);
    if (!record) {
      record = { id, type, status: "running", messages: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } };
      records.set(id, record);
    }
    if (data) {
      if (typeof data.parentAgentId === "string") record.parentAgentId = data.parentAgentId;
      if (numeric(data.depth)) record.depth = data.depth;
      if (typeof data.model === "string") record.model = data.model;
      if (typeof data.thinking === "string") record.thinking = data.thinking;
      if (typeof data.requestedThinking === "string") record.requestedThinking = data.requestedThinking;
      if (numeric(data.startedAt)) record.startedAt = data.startedAt;
    }
    return record;
  };

  pi.on("session_start", (_event, ctx) => {
    context = ctx;
    publish();
  });

  pi.on("session_shutdown", () => {
    // Flush the final ledger before the host tears the RPC pipe down. Do not
    // mark anything completed here: an unfinished agent is still unfinished.
    if (ready && context?.mode === "rpc") {
      revision += 1;
      context.ui.setStatus(v2Key, JSON.stringify({ revision, agents: [...records.values()].map(toSnapshot) }));
      context.ui.setStatus(v1Key, JSON.stringify([]));
    }
    context = undefined;
    ready = false;
    active.clear();
    records.clear();
  });

  pi.events.on("subagents:ready", () => {
    ready = true;
    publish();
  });

  pi.events.on("subagents:started", (data: unknown) => {
    const info = data as any;
    if (typeof info?.id !== "string" || typeof info.type !== "string") return;
    const record = ensure(info.id, info.type, info);
    record.status = "running";
    if (numeric(info.startedAt)) record.startedAt = info.startedAt;
    active.set(info.id, {
      id: info.id,
      type: info.type,
      ...(typeof info.parentAgentId === "string" ? { parentAgentId: info.parentAgentId } : {}),
    });
    publish();
  });

  pi.events.on("subagents:usage", (data: unknown) => {
    const info = data as any;
    if (typeof info?.id !== "string" || typeof info.type !== "string") return;
    const usage = normalizeUsage(info.usage);
    if (!usage) return;
    const record = ensure(info.id, info.type, info);
    addUsage(record.messages, usage);
    publish();
  });

  for (const name of ["subagents:completed", "subagents:failed"]) {
    pi.events.on(name, (data: unknown) => {
      const info = data as any;
      if (typeof info?.id !== "string" || typeof info.type !== "string") return;
      const record = ensure(info.id, info.type, info);
      record.status = name === "subagents:completed" ? "completed" : "failed";
      if (numeric(info.completedAt)) record.completedAt = info.completedAt;
      const own = normalizeUsage(info.ownUsage);
      if (own) record.terminal = own;
      active.delete(info.id);
      publish();
    });
  }
}
