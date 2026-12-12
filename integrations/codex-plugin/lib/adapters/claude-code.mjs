// Claude Code's side of the code hook: its PreToolUse payload as the policy's
// call, and the policy's verdict as the hook output Claude Code reads. The
// rules live in lib/code-policy.mjs; this file knows only Claude Code's shapes.

import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { commandText, normalizeToolName } from "../shell-command.mjs";

export const CLIENT = "claude-code";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];

/** A string field as text: a string as is, a finite number written out, else "". */
export function field(value) {
  if (typeof value === "string") return value;
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "";
}

/** The tool input object, {} when the payload carries none. */
export function toolInput(payload) {
  const input = payload.tool_input;
  return input && typeof input === "object" && !Array.isArray(input) ? input : {};
}

/** The prompt a call belongs to: `prompt_id`, else `turn_id`; "" when the two
 *  disagree, as lib/prompt-context.mjs promptHeaders reads them. */
export function promptOf(payload) {
  const prompt = field(payload.prompt_id);
  const turn = field(payload.turn_id);
  return prompt && turn && prompt !== turn ? "" : prompt || turn;
}

/** A Grep call with no output_mode that passes a line-only flag (`-n`, `-A`,
 *  `-B`, `-C`, `context`): the caller wants matching lines. */
function wantsLines(input) {
  if (input.output_mode) return false;
  return ["-n", "-A", "-B", "-C", "context"].some((k) => input[k] !== undefined && input[k] !== false);
}

/** The policy's call for a Read, a Grep or a Bash command; null for any other tool. */
export function parse(payload) {
  const tool = field(payload.tool_name);
  const input = toolInput(payload);
  const cwd = field(payload.cwd) || process.cwd();
  const call = {
    client: CLIENT,
    session_id: field(payload.session_id),
    tool_use_id: field(payload.tool_use_id),
    prompt_id: promptOf(payload),
    cwd,
    tool,
  };
  if (tool === "Read") {
    return { ...call, kind: "read", read: { path: field(input.file_path), offset: input.offset, limit: input.limit } };
  }
  if (tool === "Grep") {
    const grep = { pattern: input.pattern, path: input.path, output_mode: input.output_mode, input };
    return { ...call, kind: "grep", grep: { ...grep, wants_lines: wantsLines(input) } };
  }
  if (normalizeToolName(tool) === "Bash")
    return { ...call, kind: "shell", shell: { command: commandText(input), cwd } };
  return null;
}

/** The hook output Claude Code and Codex read for a verdict: `allow` for a
 *  call that runs, a permission decision for deny, the replaced tool input
 *  for rewrite. */
export function hookOutput(verdict, allow) {
  const hookSpecificOutput = { hookEventName: "PreToolUse" };
  if (verdict.action === "deny") {
    Object.assign(hookSpecificOutput, { permissionDecision: "deny", permissionDecisionReason: verdict.text });
  } else if (verdict.action === "rewrite") {
    hookSpecificOutput.updatedInput = verdict.input;
  } else {
    return { stdout: allow, exitCode: 0 };
  }
  return { stdout: JSON.stringify({ hookSpecificOutput }), exitCode: 0 };
}

export function reply(verdict) {
  return hookOutput(verdict, ALLOW_OUTPUT);
}
