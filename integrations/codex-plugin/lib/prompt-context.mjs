import { realpathSync } from "node:fs";
import { basename, dirname } from "node:path";

// Caller metadata describes hook requests even when the host supplies no prompt identity.
const ID = /^[a-zA-Z0-9_.:-]{1,128}$/;
const valid = (value) => typeof value === "string" && ID.test(value);
const HOOK_CALL = { "x-loom-call-origin": "hook", "x-loom-caller-type": "plugin" };

// The MCP entry's calls are the agent's own tool calls.
export const TOOL_CALL_HEADERS = { "X-Loom-Call-Origin": "tool", "X-Loom-Caller-Type": "agent" };

export function promptHeaders(payload = {}) {
  const headers = { ...HOOK_CALL };
  const { session_id: session, prompt_id: prompt, turn_id: turn } = payload;
  if (valid(session)) headers["x-loom-conversation-id"] = session;
  if (!(prompt && turn && prompt !== turn) && valid(prompt || turn)) {
    headers["x-loom-prompt-id"] = prompt || turn;
  }
  if (valid(payload.tool_use_id)) headers["x-loom-tool-call-id"] = payload.tool_use_id;
  if (valid(payload.hook_event_name)) headers["x-loom-hook-event"] = payload.hook_event_name;
  return headers;
}

/** Headers naming hook script `file` (`loom-capture.mjs`); none for another name. */
export function hookNameHeaders(file) {
  const name = basename(String(file || ""), ".mjs");
  return /^loom-[a-z-]+$/.test(name) ? { ...HOOK_CALL, "x-loom-hook-name": name } : {};
}

/** The hook headers for a process started as `entrypoint`, when that is a
 *  script in `hookDirectory`. Paths are compared resolved, so a symlinked
 *  install still matches. */
export function entrypointHeaders(entrypoint, hookDirectory) {
  try {
    if (dirname(realpathSync(entrypoint)) !== realpathSync(hookDirectory)) return {};
  } catch {
    return {};
  }
  return hookNameHeaders(entrypoint);
}
