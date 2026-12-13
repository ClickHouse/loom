// Claude Code's side of the code hook: its PreToolUse payload as the policy's
// call, and the policy's verdict as the hook output Claude Code reads. The
// rules live in lib/code-policy.mjs; this file knows only Claude Code's shapes.

import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { promptIdOf } from "../prompt-context.mjs";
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

/** A Loom op's MCP tool as the server lists it: `code.symbol` is `loom_code_symbol`. */
export function loomTool(op) {
  return `loom_${op.replaceAll(".", "_")}`;
}

/** How Claude Code's model sees a Loom op's MCP tool, so a deferred tool can
 *  be loaded by name: under this plugin (CLAUDE_PLUGIN_ROOT) the tools of its
 *  `.mcp.json` server `loom` are `mcp__plugin_clickhouse-loom_loom__<tool>`;
 *  elsewhere the tool as the server lists it. */
export function mcpTool(op) {
  return process.env.CLAUDE_PLUGIN_ROOT ? `mcp__plugin_clickhouse-loom_loom__${loomTool(op)}` : loomTool(op);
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
    prompt_id: field(promptIdOf(payload)),
    cwd,
    tool,
  };
  if (tool === "Read") {
    return { ...call, kind: "read", read: { path: field(input.file_path), offset: input.offset, limit: input.limit } };
  }
  if (tool === "Grep") {
    return {
      ...call,
      kind: "grep",
      grep: {
        pattern: input.pattern,
        path: input.path,
        glob: input.glob,
        output_mode: input.output_mode,
        input,
        wants_lines: wantsLines(input),
      },
    };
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
