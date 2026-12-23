// Whether a hook may read memory for its event. The prompt, subagent and file hooks ask
// `mayRecall` before they read. loom-pr-offer, which runs in every mode, asks `memoryFree`
// alone. loom-session-start asks neither: a session starts in the main thread.
import { planeEnabled, promptContextOn } from "./loom-client.mjs";
import { noRecallNow, offView } from "./session-switches.mjs";

/** The subagent types that get no memory from the hooks, in lower case, or `all`:
 *  LOOM_NO_RECALL_AGENTS, else the `no_recall_agents` option. A blank variable is
 *  unset; one that names no real type, such as `none`, clears the option. */
export function noRecallAgents(env = process.env) {
  const listed =
    String(env.LOOM_NO_RECALL_AGENTS ?? "").trim() || String(env.CLAUDE_PLUGIN_OPTION_NO_RECALL_AGENTS ?? "");
  return new Set(
    listed
      .split(",")
      .map((type) => type.trim().toLowerCase())
      .filter(Boolean),
  );
}

/** Whether the payload is of a subagent that `noRecallAgents` names: one with an
 *  `agent_id`, or of the `kind` `subagent`, its start. A main thread started as an agent
 *  type has `agent_type` and no `agent_id`: it keeps its memory. */
export function memoryFree(payload, env = process.env, kind = "") {
  if (kind !== "subagent" && !payload.agent_id) return false;
  const types = noRecallAgents(env);
  return types.has("all") || types.has(String(payload.agent_type ?? "").toLowerCase());
}

/** The first reason that keeps the hook from asking, "" for none. */
function silence({ env, payload, kind, view }) {
  if (!planeEnabled("memory", env)) return "plane";
  if (view.off) return "off_record";
  const event = kind === "prompt" || kind === "topic" ? "UserPromptSubmit" : payload.hook_event_name;
  if (kind !== "start" && noRecallNow(payload, view, event)) return "no_recall";
  // The primer and a file's memory have switches of their own.
  if (kind !== "start" && kind !== "file" && !promptContextOn(env)) return "context_off";
  return memoryFree(payload, env, kind) ? "agent" : "";
}

/** Whether the hook that handles `payload` may read memory, `{ ok, why }`. `kind` is what
 *  the memory would answer: `start`, `prompt`, `topic`, `error`, `file` or `subagent`. `why`
 *  is "" with `ok`, else `plane` (the mode runs no memory), `off_record`, `no_recall`
 *  (`loom: no-recall`), `context_off` (`prompt_context` off) or `agent` (`noRecallAgents`).
 *  The hook judges the switch of its own reads, such as `prompt_recall`. */
export function mayRecall({ env = process.env, payload, kind, view = offView(payload, { env }) }) {
  const why = silence({ env, payload, kind, view });
  return { ok: !why, why };
}
