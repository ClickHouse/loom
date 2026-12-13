// Codex's side of the code hook. Codex has no Read or Grep tool: it reads and
// searches through its shell tool, whose input may be an argv array and may
// name the directory the command runs in (`workdir`). Its payload fields and
// its hook output are Claude Code's.

import path from "node:path";
import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { promptIdOf } from "../prompt-context.mjs";
import { commandText, normalizeToolName } from "../shell-command.mjs";
import { field, hookOutput, loomTool, toolInput } from "./claude-code.mjs";

export const CLIENT = "codex";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];

// Its model sees a Loom op's MCP tool as the server lists it, whatever
// CLAUDE_PLUGIN_ROOT says.
export const mcpTool = loomTool;

// Codex documents no limit on what one call shows the model.
export const READ_CAPS = Object.freeze({});

// The Loom tools a hook answer names. Codex's MCP calls carry no session, so
// the server cannot tell that the agent called one after an answer: the hook
// sees the call and records it (lib/code-policy.mjs, kind "tool_call").
const ANSWER_TOOL_RE = /(?:^|__)loom_code_(symbol|callers)$/;

/** The policy's call for a shell command, or for a call of a Loom tool a hook
 *  answer names (`tool_call`); null for any other tool. */
export function parse(payload) {
  const tool = field(payload.tool_name);
  const call = {
    client: CLIENT,
    session_id: field(payload.session_id),
    tool_use_id: field(payload.tool_use_id),
    prompt_id: field(promptIdOf(payload)),
  };
  const answerTool = ANSWER_TOOL_RE.exec(tool);
  if (answerTool) {
    const op = `code.${answerTool[1]}`;
    return {
      ...call,
      cwd: field(payload.cwd) || process.cwd(),
      tool: loomTool(op),
      kind: "tool_call",
      tool_call: { op },
    };
  }
  if (normalizeToolName(tool) !== "Bash") return null;
  const input = toolInput(payload);
  const base = field(payload.cwd) || process.cwd();
  const cwd = field(input.workdir) ? path.resolve(base, field(input.workdir)) : base;
  return { ...call, cwd, tool, kind: "shell", shell: { command: commandText(input), cwd } };
}

export function reply(verdict) {
  return hookOutput(verdict, ALLOW_OUTPUT);
}
