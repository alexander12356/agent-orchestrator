import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "run_unity_worker",
    label: "Run local Unity Worker",
    description: "Execute this task's already approved plan on the attached Unity Worker. Call exactly once; do not retry.",
    parameters: Type.Object({}),
    async execute(_id, _params, _signal, _update, ctx) {
      if (ctx.mode !== "rpc") throw new Error("This tool requires the orchestrator RPC host");
      const result = await ctx.ui.input("orchestrator.unity.run.v1");
      if (result === undefined) throw new Error("Unity request cancelled or already used");
      return { content: [{ type: "text", text: result }], details: {} };
    },
  });
}
