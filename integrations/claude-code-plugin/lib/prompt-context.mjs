import { realpathSync } from "node:fs";
import { basename, dirname } from "node:path";
import { ID_RE } from "./code-contract.mjs";

const valid = (value) => typeof value === "string" && ID_RE.test(value);
// Every hook request declares its origin, even when the host supplies no prompt identity.
const HOOK_CALL = { "x-loom-call-origin": "hook", "x-loom-caller-type": "plugin" };

/** The prompt a hook payload belongs to: `prompt_id`, else `turn_id`; "" when
 *  the two disagree or neither is set. */
export function promptIdOf(payload) {
  const { prompt_id: prompt, turn_id: turn } = payload;
  return prompt && turn && prompt !== turn ? "" : prompt || turn || "";
}

export function promptHeaders(payload = {}) {
  const headers = { ...HOOK_CALL };
  const prompt = promptIdOf(payload);
  if (valid(payload.session_id)) headers["x-loom-conversation-id"] = payload.session_id;
  if (valid(prompt)) headers["x-loom-prompt-id"] = prompt;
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
