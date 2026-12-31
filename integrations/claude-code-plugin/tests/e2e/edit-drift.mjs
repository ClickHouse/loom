// The plugin's shipped hooks as one session in the checkout this process starts in, for a
// test in another process that asks the server the questions itself
// (tests/integration/test_edit_drift.py).
//
//   LOOM_BASE_URL=<url> LOOM_API_KEY=<token> LOOM_WORKING_TREE=note|send node edit-drift.mjs <origin>
//
// `origin` is the checkout's remote. Once the session has started, prints {namespace}, the
// code namespace its repository cache names, "" for none. Then for each line on stdin, a
// call {tool, input, answer} of a Loom tool with the result it got, prints {note}, the
// context the hooks after that call add. Ends when stdin does.
import { randomUUID } from "node:crypto";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

import { readCache } from "../../lib/repo-due.mjs";
import { cleanedUp, openSession } from "../hook-session.mjs";

const PLUGIN = fileURLToPath(new URL("../..", import.meta.url));
const TOOL_PREFIX = "mcp__plugin_clickhouse-loom_loom__";

const { LOOM_BASE_URL, LOOM_API_KEY, LOOM_WORKING_TREE } = process.env;
const print = (row) => console.log(JSON.stringify(row));

const session = await openSession({
  plugin: PLUGIN,
  cwd: process.cwd(),
  // A hook that threw says so on stderr.
  env: { LOOM_BASE_URL, LOOM_API_KEY, LOOM_WORKING_TREE, LOOM_HOOK_DEBUG: "on" },
  sessionId: randomUUID(),
  origin: process.argv[2],
});

async function fire(...args) {
  const { context, outputs } = await session.fire(...args);
  for (const { stderr } of outputs) process.stderr.write(stderr);
  return context;
}

await cleanedUp(async () => {
  await fire("SessionStart", {}, { tool: "startup" });
  const asked = { serverUrl: LOOM_BASE_URL, token: LOOM_API_KEY };
  print({ namespace: readCache(session.cwd, Date.now(), session.tmp, asked)?.namespace ?? "" });
  for await (const line of readline.createInterface({ input: process.stdin })) {
    const { tool, input, answer } = JSON.parse(line);
    const result = { tool_response: { structuredContent: answer } };
    print({ note: await fire("PostToolUse", result, { tool: TOOL_PREFIX + tool, input }) });
  }
}, session.close);
