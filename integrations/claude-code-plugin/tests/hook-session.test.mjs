// The session the replays drive the hooks through (hook-session.mjs): what it takes as a
// hook's context, and what it refuses.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { SWITCHES_NOTICE } from "../lib/session-switches.mjs";
import { openSession, scriptedPlugin } from "./hook-session.mjs";
import { withEnv } from "./host-env.mjs";
import { startStub } from "./replay/stub.mjs";

const PLUGIN = fileURLToPath(new URL("..", import.meta.url));
const json = (text) => JSON.stringify({ hookSpecificOutput: { additionalContext: text } });

/** A session of the scriptedPlugin of `hooks`. */
async function session(t, hooks) {
  const plugin = scriptedPlugin(t, hooks);
  const opened = await withEnv({ LOOM_ORG: "mine" }, () =>
    openSession({ plugin, sessionId: "s1", env: { LOOM_API_KEY: "k" } }),
  );
  t.after(() => opened.close());
  return opened;
}
const prints = (text) => `process.stdout.write(${JSON.stringify(text)});`;

test("a hook's additionalContext is its context, joined in the order hooks.json lists them", async (t) => {
  const late = `setTimeout(() => { ${prints(json("first"))} }, 200);`;
  const { fire } = await session(t, { PostToolUse: [late, prints(json("second")), prints("{}")] });
  assert.equal((await fire("PostToolUse", {}, { tool: "Read" })).context, "first\nsecond");
});

test("plain text is the context of a start and of a prompt", async (t) => {
  const { fire } = await session(t, { SessionStart: [prints("primer\n")], UserPromptSubmit: [prints("pointer")] });
  assert.equal((await fire("SessionStart", {}, { tool: "startup" })).context, "primer");
  assert.equal((await fire("UserPromptSubmit", { prompt: "x" })).context, "pointer");
});

test("plain text at another event is refused", async (t) => {
  const { fire } = await session(t, { PostToolUse: [prints("a stray line")] });
  await assert.rejects(
    fire("PostToolUse", {}, { tool: "Read" }),
    /PostToolUse-0 PostToolUse: plain text: a stray line/,
  );
});

test("a hook that fails is refused with its name and stderr", async (t) => {
  const { fire } = await session(t, { Stop: ['process.stderr.write("no token"); process.exitCode = 3;'] });
  await assert.rejects(fire("Stop"), /Stop-0 Stop: exit 3 no token/);
});

test("JSON that does not parse is refused", async (t) => {
  const { fire } = await session(t, { UserPromptSubmit: [prints('{"hookSpecificOutput":')] });
  await assert.rejects(fire("UserPromptSubmit", { prompt: "x" }), /UserPromptSubmit-0 UserPromptSubmit: broken JSON/);
});

test("a hook gets the call on stdin and no LOOM_ setting of the developer's own", async (t) => {
  const echo = `let raw = ""; for await (const chunk of process.stdin) raw += chunk;
    const loom = Object.keys(process.env).filter((name) => name.startsWith("LOOM_"));
    process.stdout.write(JSON.stringify({ hookSpecificOutput: { additionalContext: JSON.stringify([loom, JSON.parse(raw)]) } }));`;
  const opened = await session(t, { PostToolUse: [echo] });
  const { context } = await opened.fire(
    "PostToolUse",
    { tool_response: 1 },
    { tool: "Read", input: { file_path: "a" } },
  );
  assert.deepEqual(JSON.parse(context), [
    ["LOOM_API_KEY"],
    {
      session_id: "s1",
      cwd: opened.cwd,
      hook_event_name: "PostToolUse",
      transcript_path: opened.transcript,
      tool_name: "Read",
      tool_input: { file_path: "a" },
      tool_response: 1,
    },
  ]);
});

test("a session has settled once its detached jobs are done", async (t) => {
  const { tmp, settled } = await session(t, {});
  const job = path.join(tmp, "loom-record-Stop-1-2.json");
  fs.writeFileSync(job, "{}");
  let done = false;
  const waited = settled().then(() => (done = true));
  await delay(700);
  assert.equal(done, false);
  fs.rmSync(job);
  await waited;
});

/** The directory and `close` of a session with a job that never ends. */
async function unsettled(t) {
  const { tmp, close } = await openSession({ plugin: PLUGIN, sessionId: "s1" });
  fs.writeFileSync(path.join(tmp, "loom-record-Stop-1-2.json"), "{}");
  let now = Date.now();
  t.mock.method(Date, "now", () => (now += 60_000));
  return { dir: path.dirname(tmp), close };
}
const LEFT = /did not settle: \["loom-record-Stop-1-2\.json"\]/;

test("a session that does not settle says what is left, and leaves no directory", async (t) => {
  const { dir, close } = await unsettled(t);
  await assert.rejects(close(), LEFT);
  assert.equal(fs.existsSync(dir), false);
});

test("a session that does not settle says what is left also when its directory is in use", async (t) => {
  const { dir, close } = await unsettled(t);
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  t.mock.method(fs.promises, "rm", () => Promise.reject(new Error("EBUSY")));
  await assert.rejects(close(), LEFT);
});

test("the plugin's own start prints no one-time notice in a checkout whose remote is given", async (t) => {
  const stub = await startStub({});
  const opened = await openSession({
    plugin: PLUGIN,
    sessionId: "s2",
    env: { LOOM_BASE_URL: stub.url, LOOM_API_KEY: "test-token" },
    origin: "https://github.com/example/app.git",
    requests: () => stub.requests.length,
  });
  t.after(async () => {
    await opened.close();
    await stub.close();
  });
  const { outputs } = await opened.fire("SessionStart", {}, { tool: "startup" });
  assert.equal(outputs.length, 1);
  assert.ok(
    stub.requests.some(({ op }) => op === "context.pack"),
    "the start ran",
  );
  assert.ok(!outputs[0].stdout.includes(SWITCHES_NOTICE.text.slice(0, 40)), outputs[0].stdout);
});
