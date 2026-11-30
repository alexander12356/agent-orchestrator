// Bridge the documented pi-subagents extension bus to Pi's RPC status records.
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const key = "orchestrator.subagents.v1";

type Agent = { id: string; type: string; parentAgentId?: string };

export default function (pi: ExtensionAPI) {
  let context: ExtensionContext | undefined;
  let ready = false;
  const active = new Map<string, Agent>();
  const publish = () => {
    if (ready && context?.mode === "rpc") {
      context.ui.setStatus(key, JSON.stringify([...active.values()]));
    }
  };

  pi.on("session_start", (_event, ctx) => {
    context = ctx;
    publish();
  });
  pi.on("session_shutdown", () => {
    context = undefined;
    ready = false;
    active.clear();
  });
  pi.events.on("subagents:ready", () => {
    ready = true;
    publish();
  });
  pi.events.on("subagents:started", (data: unknown) => {
    const agent = data as Partial<Agent> | undefined;
    if (typeof agent?.id !== "string" || typeof agent.type !== "string") return;
    const { id, type, parentAgentId } = agent;
    active.set(id, { id, type, ...(typeof parentAgentId === "string" ? { parentAgentId } : {}) });
    publish();
  });
  for (const name of ["subagents:completed", "subagents:failed"]) {
    pi.events.on(name, (data: unknown) => {
      const id = (data as Partial<Agent> | undefined)?.id;
      if (typeof id === "string" && active.delete(id)) publish();
    });
  }
}
