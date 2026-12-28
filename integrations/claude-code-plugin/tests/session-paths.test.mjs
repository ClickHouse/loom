import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { sessionPathKeys } from "../lib/session-paths.mjs";
import { pathKeys } from "../lib/topic-shift.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const hook = (name) => fileURLToPath(new URL(`../hooks/${name}.mjs`, import.meta.url));
const LAUNCHER = hook("loom-record");
const SESSION = "session-paths-1";
const PACK = {
  section_meta: { memories: { abstain: false, retrieval_confidence: 0.8 } },
  blocks: [{ section: "memories", label: "recall.memories", rendered: "- a note", citations: ["memory:n/k"] }],
};

/** A session in a temp directory: `run(script, args, payload, env)` starts a hook of it,
 *  `triggers` are those of the memory requests a fake Loom got, `noted` the path keys on disk. */
async function session(t) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-session-paths-"));
  const triggers = [];
  const server = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      if (req.url === "/v1/context.pack") triggers.push(req.headers["x-loom-recall-trigger"]);
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(req.url === "/v1/context.pack" ? PACK : {}));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  // No credential: the launcher starts no copy, and the files are noted all the same.
  const base = {
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_FILE_CONTEXT: "off",
    LOOM_PROMPT_RECALL: "topic",
    LOOM_HOOK_DEBUG: "on",
  };
  const run = (script, args, payload, env = {}) =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [script, ...args], { cwd: tmp, env: hostEnv({ ...base, ...env }) });
      let err = "";
      child.on("error", reject);
      child.stdout.resume();
      child.stderr.on("data", (chunk) => (err += chunk));
      child.on("close", (code) => {
        assert.deepEqual({ code, err }, { code: 0, err: "" });
        resolve();
      });
      child.stdin.end(JSON.stringify({ session_id: SESSION, cwd: "/w", hook_event_name: args[0], ...payload }));
    });
  return { tmp, triggers, run, noted: () => withTmpdir(tmp, () => sessionPathKeys(SESSION)) };
}

const read = (file) => ({ tool_name: "Read", tool_input: { file_path: file }, tool_response: { type: "text" } });
const after = (run, payload, env) => run(LAUNCHER, ["PostToolUse"], payload, env);

test("a file read long ago is no new file", async (t) => {
  const { run, triggers, noted } = await session(t);
  const signedIn = { LOOM_API_KEY: "test-token" };
  const ask = (prompt) => run(hook("loom-prompt-recall"), ["UserPromptSubmit"], { prompt }, signedIn);
  await ask("why does the login test fail on the second attempt?");
  // The launcher's processes of one turn run side by side.
  const files = ["/w/src/billing/export.py", ...Array.from({ length: 44 }, (_, i) => `/w/lib/part${i}/mod.py`)];
  for (let i = 0; i < files.length; i += 9) {
    await Promise.all(files.slice(i, i + 9).map((file) => after(run, read(file))));
  }
  assert.equal(noted().length, 2 * files.length);
  await run(hook("loom-file-context"), ["PreCompact"], { trigger: "auto" }, signedIn);
  await ask("yes, and run the login test again");
  await ask("fix src/billing/export.py totals rounding");
  assert.deepEqual(triggers, ["first_prompt", "compaction"]);
  await ask("fix src/billing/import.py currency parsing");
  assert.deepEqual(triggers, ["first_prompt", "compaction", "topic"]);
});

test("a file is noted once, read or edited, by a subagent too, in mode `topic` alone", async (t) => {
  const { run, noted } = await session(t);
  const file = "/w/src/app.py";
  await after(run, read(file), { LOOM_PROMPT_RECALL: "first" });
  assert.deepEqual(noted(), []);
  await after(run, { ...read(file), agent_id: "a1" });
  await after(run, { tool_name: "Edit", tool_input: { file_path: file, old_string: "a", new_string: "b" } });
  assert.deepEqual(noted(), pathKeys(file));
  await after(run, { tool_name: "Bash", tool_input: { command: "sed -n '1,20p' docs/guide.md" }, tool_response: {} });
  assert.deepEqual(noted(), [...pathKeys(file), ...pathKeys("/w/docs/guide.md")]);
});

test("Codex notes the files of a patch, and off the record no client notes any", async (t) => {
  const { tmp, run, noted } = await session(t);
  const patch = { tool_name: "apply_patch", tool_input: { input: "*** Begin Patch\n*** Update File: setup.py\n" } };
  const codex = (payload) => run(hook("loom-capture"), ["PostToolUse", "codex"], payload);
  await codex(patch);
  assert.deepEqual(noted(), pathKeys("/w/setup.py"));
  writeDurable(durablePath("sessions", SESSION, { env: { HOME: tmp } }), {
    ...newRecord({ session_id: SESSION }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  await codex(read("/w/src/secret.py"));
  await after(run, read("/w/src/secret.py"));
  assert.deepEqual(noted(), pathKeys("/w/setup.py"));
});
