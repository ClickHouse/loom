// The memories a session likely used (lib/likely-used.mjs): from what the hooks print and the
// calls after it, to the keys the run's close sends.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  LIKELY_KEYS_MAX,
  fileRecords,
  likelyUsed,
  memoryKeys,
  noteAgentCall,
  noteServed,
  noteSpoken,
  packRecords,
} from "../lib/likely-used.mjs";
import { appendLog, readLog } from "../lib/session-log.mjs";
import { sessionStatePath } from "../lib/tmp-state.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";
import { codexManifest, runHook, settled, wired } from "./mode-session.mjs";

const CODEX = fileURLToPath(new URL("../../codex-plugin", import.meta.url));
const SESSION = "likely-used-1";
const HOME = "coding";
const NOTE = { keys: ["ch-port"], text: "- [ch-port] Start ClickHouse with `make ch-up`." };
const bash = (command) => ({ session_id: SESSION, cwd: "/w", tool_name: "Bash", tool_input: { command } });
const serve = (...records) => noteServed(SESSION, "", records);

/** Run `body` in a temp directory of its own, on a clock that moves only by `later()`. */
function inSession(t, body) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-likely-used-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  // Node 18's mock timers cannot hold the clock.
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  return withTmpdir(tmp, () => body((ms = 1000) => (now += ms)));
}

test("a command the note taught is likely used", (t) =>
  inSession(t, (later) => {
    noteSpoken(SESSION, "the integration tests fail to connect");
    serve(NOTE, { keys: ["other"], text: "- [other] Format with `make format`." });
    later();
    noteAgentCall(bash("cd /w && LOG=1 make ch-up && pytest -q tests/integration"));
    assert.deepEqual(likelyUsed(SESSION), ["ch-port"]);
  }));

test("a flag, a variable and a path of a note count as its command does", (t) =>
  inSession(t, (later) => {
    const text = "- [k] Pass `--lock-timeout` with LOOM_CH_PORT set; see deploy/clickhouse/users.xml.";
    for (const [i, command] of [
      "psql --lock-timeout 5",
      "LOOM_CH_PORT=19000 pytest",
      "cat ./clickhouse/users.xml",
    ].entries()) {
      const session_id = `${SESSION}-${i}`;
      noteServed(session_id, "", [{ keys: ["k"], text }]);
      later();
      noteAgentCall({ ...bash(command), session_id });
      assert.deepEqual(likelyUsed(session_id), ["k"], command);
    }
  }));

test("what the person typed or the agent had already used is no sign of the note", (t) =>
  inSession(t, (later) => {
    const text = "- [k] Run `make ch-up`, then `make migrate`.";
    // Typed without backticks, after a word.
    noteSpoken(SESSION, "please run make ch-up first");
    noteAgentCall(bash("make migrate"));
    later();
    serve({ keys: ["k"], text });
    later();
    noteAgentCall(bash("make ch-up"));
    noteAgentCall(bash("make migrate"));
    // Every session runs these.
    serve({ keys: ["git"], text: "- [git] Use `git commit --verbose`, `git status` and `npm install`." });
    later();
    noteAgentCall(bash("git status && git commit --verbose && npm install"));
    assert.deepEqual(likelyUsed(SESSION), []);
  }));

test("a call that began before the note came did not use it", (t) =>
  inSession(t, (later) => {
    later();
    serve(NOTE);
    later(100);
    noteAgentCall({ ...bash("make ch-up"), duration_ms: 1000 });
    assert.deepEqual(likelyUsed(SESSION), []);
  }));

test("the note at a file is not used by the call that opened, edited or patched the file", (t) =>
  inSession(t, (later) => {
    const file = "/w/server/auth.py";
    const calls = {
      Edit: { file_path: file, old_string: "a", new_string: "b" },
      Write: { file_path: file, content: "a" },
      apply_patch: { input: "*** Begin Patch\n*** Update File: server/auth.py\n" },
      Read: { file_path: file },
      Bash: { command: "sed -n '1,20p' server/auth.py" },
    };
    const line = "- Tokens are checked in server/auth.py and server/roles.py. [id: auth]";
    const records = fileRecords([{ id: `${HOME}/auth`, line, binding: false }], HOME);
    for (const [tool, input] of Object.entries(calls)) {
      for (const took of [{}, { duration_ms: 5 }]) {
        const call = { session_id: `${tool}-${"duration_ms" in took}`, cwd: "/w", tool_name: tool, tool_input: input };
        noteServed(call.session_id, "", records, { call });
        later(50);
        noteAgentCall({ ...call, ...took });
        assert.deepEqual(likelyUsed(call.session_id), [], tool);
        noteAgentCall({ ...call, tool_name: "Read", tool_input: { file_path: "/w/server/roles.py" } });
        assert.deepEqual(likelyUsed(call.session_id), ["auth"], `${tool}, then the note's other file`);
      }
    }
  }));

test("the call that brings a note uses one served before it", (t) =>
  inSession(t, (later) => {
    serve({ keys: ["start"], text: "- [start] Roles are read in server/auth.py." });
    later();
    const call = { ...bash(""), tool_name: "Edit", tool_input: { file_path: "/w/server/auth.py" } };
    const line = "- Tokens are checked in server/auth.py. [id: auth]";
    noteServed(SESSION, "", fileRecords([{ id: `${HOME}/auth`, line, binding: false }], HOME), { call });
    later(50);
    noteAgentCall(call);
    assert.deepEqual(likelyUsed(SESSION), ["start"]);
  }));

test("a subagent uses only what it was served itself", (t) =>
  inSession(t, (later) => {
    serve(NOTE);
    noteServed(SESSION, "a1", [{ keys: ["sub"], text: "- [sub] Use `make lint`." }]);
    later();
    noteAgentCall({ ...bash("make lint") });
    noteAgentCall({ ...bash("make ch-up"), agent_id: "a1" });
    assert.deepEqual(likelyUsed(SESSION), []);
  }));

test("a citation gives the key whole and at each `#`, a private note's too, and no other namespace's", () => {
  assert.deepEqual(memoryKeys("memory:coding/ci/issue#12", HOME), ["ci/issue#12", "ci/issue"]);
  for (const cite of ["memory:team/ci", "decision:coding/ci", "memory:coding", ""]) {
    assert.deepEqual(memoryKeys(cite, HOME), [], cite);
  }
  const printed = [
    { cite: "memory:me/rent", text: "a", section: "private_notes" },
    { cite: "memory:me/rent", text: "a", section: "taken_up_memories" },
  ];
  assert.deepEqual(packRecords(printed, HOME), [
    { keys: ["rent"], text: "a" },
    { keys: [], text: "a" },
  ]);
  const rows = [
    { id: "me/rent", line: "a", private: true },
    { id: "team/ci", line: "a" },
  ];
  assert.deepEqual(fileRecords(rows, HOME), [{ keys: ["rent"], text: "a" }]);
});

test("the notes a Loom tool answered count, a private one's too, and another namespace's never", (t) =>
  inSession(t, (later) => {
    const memory = {
      results: [
        { memory_key: "ch-port", content_excerpt: "Start it with `make ch-up`." },
        { memory_key: "team-port", namespace: "team", content_excerpt: "Or with `make ch-start`." },
      ],
      private_results: [{ memory_key: "mine", namespace: "me", private: true, content_excerpt: "Use `make ch-own`." }],
    };
    noteAgentCall({
      ...bash(""),
      tool_name: "mcp__plugin_loom_loom__loom_search",
      tool_input: { query: "clickhouse" },
      tool_response: { structuredContent: { memory } },
      duration_ms: 40,
    });
    later();
    noteAgentCall(bash("make ch-up || make ch-start || make ch-own"));
    assert.deepEqual(likelyUsed(SESSION), ["ch-port", "mine"]);
  }));

test("a per-item decision a Loom tool answered never counts: a viewer its item's list leaves out reads the run", (t) =>
  inSession(t, (later) => {
    const decision = { memory_key: "decision:ci~864218edc82090a5", access: "per_item" };
    const memory = {
      results: [
        { memory_key: "ch-port", content_excerpt: "Start it with `make ch-up`." },
        { ...decision, content_excerpt: "Pin it with `make ch-pin`." },
      ],
    };
    const search = { tool_name: "mcp__plugin_loom_loom__loom_search", tool_input: { query: "clickhouse" } };
    noteAgentCall({ ...bash(""), ...search, tool_response: { structuredContent: { memory } }, duration_ms: 40 });
    const freeze = { memory_key: "decision:deploy~80f1aa386b833097", access: "per_item", found: true };
    noteAgentCall({
      ...bash(""),
      tool_name: "mcp__plugin_loom_loom__loom_memory_get",
      tool_input: { memory_key: freeze.memory_key },
      tool_response: { ...freeze, value: "Freeze with `make deploy-freeze`." },
      duration_ms: 40,
    });
    later();
    noteAgentCall(bash("make ch-up && make ch-pin && make deploy-freeze"));
    assert.deepEqual(likelyUsed(SESSION), ["ch-port"]);
  }));

test("a log in any order gives the same keys, and holds no text", (t) =>
  inSession(t, (later) => {
    noteSpoken(SESSION, "run make migrate");
    for (const step of ["one", "two", "three"]) {
      later();
      serve({ keys: [step], text: `- [${step}] Run \`make ${step}\`, then \`make migrate\`.` });
      later();
      noteAgentCall(bash(step === "two" ? "make migrate" : `make ${step} && make migrate`));
    }
    assert.deepEqual(likelyUsed(SESSION), ["one", "three"]);
    const lines = readLog("likely-used", SESSION);
    assert.doesNotMatch(JSON.stringify(lines), /make|migrate/);
    for (let turn = 0; turn < lines.length; turn += 1) {
      const mixed = `${SESSION}-${turn}`;
      for (const line of [...lines.slice(turn), ...lines.slice(0, turn)].reverse())
        appendLog("likely-used", mixed, line);
      assert.deepEqual(likelyUsed(mixed), ["one", "three"], `from line ${turn}`);
    }
  }));

test("the close names as many keys as the server takes", (t) =>
  inSession(t, (later) => {
    const steps = Array.from({ length: LIKELY_KEYS_MAX + 5 }, (_, i) => `step${i}`);
    for (const step of steps) serve({ keys: [step], text: `- [${step}] Run \`make ${step}\`.` });
    later();
    for (const step of steps) noteAgentCall(bash(`make ${step}`));
    assert.deepEqual(likelyUsed(SESSION), steps.slice(0, LIKELY_KEYS_MAX));
  }));

/** The closes a fake Loom gets of a Codex session of one `prompt` and one `command`, its
 *  hooks the ones that Codex's hooks.json names, with the recall's one note NOTE. */
async function codexCloses(t, { prompt, command, env = {} }) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-likely-codex-"));
  const closes = [];
  let heard = 0;
  const pack = {
    section_meta: { memories: { abstain: false, retrieval_confidence: 0.8 } },
    blocks: [
      { section: "memories", label: "recall.memories", rendered: NOTE.text, citations: [`memory:${HOME}/ch-port`] },
    ],
  };
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      heard += 1;
      const op = req.url.replace("/v1/", "");
      if (op === "run.complete") closes.push(JSON.parse(raw));
      const answer = { "context.pack": pack, "run.begin": { run_id: `cx-${SESSION}` } }[op] ?? {};
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answer));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  const manifest = codexManifest(JSON.parse(fs.readFileSync(path.join(CODEX, "hooks", "hooks.json"), "utf8")));
  const hookEnv = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: "test-token",
    LOOM_NAMESPACE: HOME,
    LOOM_AUTO_SIGNUP: "off",
    ...env,
  });
  const fire = async (event, payload) => {
    const stdin = JSON.stringify({ session_id: SESSION, cwd: tmp, hook_event_name: event, ...payload });
    const hooks = wired(manifest, event, payload.tool_name, payload.tool_input);
    const ran = await Promise.all(hooks.map((hook) => runHook(hook, CODEX, hookEnv, tmp, stdin)));
    for (const { script, code, stderr } of ran) assert.deepEqual({ code, stderr }, { code: 0, stderr: "" }, script);
    return ran.map(({ stdout }) => stdout).join("");
  };
  assert.match(await fire("UserPromptSubmit", { prompt }), /make ch-up/, "the note is printed");
  await fire("PostToolUse", {
    tool_name: "exec_command",
    tool_input: { cmd: command },
    tool_response: { output: "ok" },
  });
  await fire("SessionEnd", { reason: "exit" });
  await settled(tmp, () => heard);
  const noted = withTmpdir(tmp, () => fs.existsSync(sessionStatePath("likely-used", SESSION, { ext: ".jsonl" })));
  return { closes: closes.map((close) => close.memories_likely_used), noted };
}

test("what the person typed blocks the span in Codex", async (t) => {
  const command = "make ch-up";
  const asked = await codexCloses(t, { prompt: "why do the integration tests fail to connect?", command });
  assert.deepEqual(asked, { closes: [["ch-port"]], noted: true });
  const typed = await codexCloses(t, { prompt: "fix the integration tests, run make ch-up before them", command });
  assert.deepEqual(typed, { closes: [undefined], noted: true });
});

test("with the switch off nothing is noted and the close names no key", async (t) => {
  const prompt = "why do the integration tests fail to connect?";
  const off = await codexCloses(t, { prompt, command: "make ch-up", env: { LOOM_LIKELY_USED: "off" } });
  assert.deepEqual(off, { closes: [undefined], noted: false });
});
