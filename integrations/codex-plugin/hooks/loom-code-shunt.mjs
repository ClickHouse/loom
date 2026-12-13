#!/usr/bin/env node
// loom-code-shunt — PreToolUse: the code hook's entry. Inside a loom-indexed
// repository it refuses a whole-file read of a file over LOOM_SHUNT_MAX_LINES
// with the file's declarations, a one-file grep for a symbol with its
// definition and, with LOOM_SHUNT_READ_CAP set, a ranged read longer than the
// cap with the declarations in its span; it answers a GitHub issue search from
// the tracker record.
//
// One policy for every client (lib/code-policy.mjs, whose rules are
// lib/code-shunt.mjs, and lib/tracker-shunt.mjs for the issue search), and one
// thin adapter per client (lib/adapters/<client>.mjs) that turns the client's
// payload into a call and the verdict into the client's output. The client is
// the one hookClient() (lib/hook-client.mjs) names: the script's second
// argument, after the event (`PreToolUse codex`), else LOOM_CLIENT. With none
// named, or one with no adapter, it is Claude Code.
//
// Claude Code starts it before a Read or a Grep, and before a shell command
// only when the command runs `gh` (hooks.json): any other shell command is a
// read or a search the agent chose, waits for no process and is never
// refused. Codex reads files through its shell and starts it before every
// shell command.
//
// The code rules run while planeEnabled("code") and LOOM_CODE_SHUNT are on;
// the issue search asks the tracker, which also needs planeEnabled("memory")
// (lib/tracker-shunt.mjs). Neither runs off the record or for a tool call of
// a `loom: no-recall` prompt (lib/session-switches.mjs): the native tool runs.
//
// Output: the client's allow output (nothing, for Claude Code and Codex), one
// `deny` whose reason carries the index's answer, or the tool input replaced.
// Whatever fails or hangs (the adapter's import, the payload, the policy), the
// hook prints the allow output and exits 0 by DEADLINE_MS. This file and the
// modules it imports statically import nothing that could fail or hang.
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import { resolveTimeoutMs } from "../lib/hook-bounds.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import { readStdinObject } from "../lib/hook-stdin.mjs";
import { ghIssueSearchInCommand, parseBashBulkSegments } from "../lib/shell-command.mjs";

const ADAPTERS = Object.freeze({
  "claude-code": "../lib/adapters/claude-code.mjs",
  codex: "../lib/adapters/codex.mjs",
});
const START = Date.now();
// The whole hook, network included, ends within the repository lookup's
// bound plus room for one answer; past it the tool call proceeds unjudged.
const DEADLINE_MS = resolveTimeoutMs() + 4000;
const named = hookClient();
const client = Object.hasOwn(ADAPTERS, named) ? named : "claude-code";
const allow = ALLOW_BY_CLIENT[client] ?? "";

let printed = false;
/** Print the reply at most once, then exit 0 once stdout has drained. */
function finish(text) {
  if (printed) return;
  printed = true;
  try {
    process.stdout.write(text ? `${text}\n` : "", () => process.exit(0));
  } catch {
    process.exit(0);
  }
}
// A closed stdout must not turn into a crash: every client reads exit 0 as allow.
process.stdout.on("error", () => process.exit(0));
// Held, not unref'd: a module that stalls with nothing pending still ends in
// the allow output rather than an exit with none.
setTimeout(() => finish(allow), DEADLINE_MS);

async function main() {
  const payload = await readStdinObject();
  const { noRecallNow, offView } = await import("../lib/session-switches.mjs");
  const view = offView(payload);
  if (view.off || noRecallNow(payload, view, "PreToolUse")) return finish(allow);
  const adapter = await import(ADAPTERS[client]);
  const call = adapter.parse(payload);
  if (!call) return finish(adapter.ALLOW_OUTPUT);
  const ctx = { deadline: START + DEADLINE_MS, segments: [], mcpTool: adapter.mcpTool };
  if (call.kind === "shell") {
    const search = ghIssueSearchInCommand(call.shell.command);
    if (search) {
      const { judgeTracker } = await import("../lib/tracker-shunt.mjs");
      const verdict = await judgeTracker(call, search, ctx);
      if (verdict) return finish(adapter.reply(verdict).stdout);
    }
    ctx.segments = parseBashBulkSegments(call.shell.command);
  }
  const { judge } = await import("../lib/code-policy.mjs");
  return finish(adapter.reply(await judge(call, ctx)).stdout);
}

main().catch(() => finish(allow));
