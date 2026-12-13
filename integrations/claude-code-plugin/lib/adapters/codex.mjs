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

/** The policy's call for a shell command; null for any other tool. */
export function parse(payload) {
  const tool = field(payload.tool_name);
  if (normalizeToolName(tool) !== "Bash") return null;
  const input = toolInput(payload);
  const base = field(payload.cwd) || process.cwd();
  const cwd = field(input.workdir) ? path.resolve(base, field(input.workdir)) : base;
  return {
    client: CLIENT,
    session_id: field(payload.session_id),
    tool_use_id: field(payload.tool_use_id),
    prompt_id: field(promptIdOf(payload)),
    cwd,
    tool,
    kind: "shell",
    shell: { command: commandText(input), cwd },
  };
}

export function reply(verdict) {
  return hookOutput(verdict, ALLOW_OUTPUT);
}
