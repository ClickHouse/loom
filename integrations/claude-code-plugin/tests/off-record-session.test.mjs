import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { OFF_RECORDERS, RECORDERS, WAITED } from "../hooks/loom-record.mjs";
import { durablePath, readDurable, writeDurable } from "../lib/durable-state.mjs";
import { processIdentity, publishProject } from "../lib/mcp-project.mjs";
import { OFF_GOAL, offAllows } from "../lib/off-record-gate.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { A_OFF, agentLine, confirmationText } from "../lib/session-switches.mjs";
import { hostEnv } from "./host-env.mjs";
import { runSession } from "./mode-session.mjs";
import { switchesShown } from "./shown-notices.mjs";

const PLUGIN = fileURLToPath(new URL("..", import.meta.url));
const CODEX = path.join(PLUGIN, "..", "codex-plugin");
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;

/**
 * What each script may send while its session is off the record:
 *   held    nothing: it returns, the launcher does not start it, or the send
 *           gate refuses what it asks (lib/off-record-gate.mjs);
 *   ledger  the run's mark alone (a withheld run.begin, a run.complete with
 *           no final response);
 *   local   never anything, off or on.
 * A script any wiring starts, or the launcher runs, must be listed here.
 */
const OFF_RECORD_HOOKS = {
  "loom-record": "ledger",
  "loom-run": "ledger",
  "loom-session-start": "held",
  "loom-capture": "held",
  "loom-conversation": "held",
  "loom-usage": "held",
  "loom-working-memory": "held",
  "loom-session-memory": "held",
  "loom-session-brief": "held",
  "loom-code-shunt": "held",
  "loom-file-context": "held",
  "loom-prompt-recall": "held",
  "loom-prompt-pack": "held",
  "loom-prompt-rows": "held",
  "loom-blast-radius": "held",
  "loom-test-gate": "held",
  "loom-validate-gate": "held",
  "loom-namespace-health": "held",
  "loom-session-switch": "local",
  "loom-tool-hold": "local",
  "loom-test-limit": "local",
  "loom-test-report": "local",
  "loom-mentor-hint": "local",
};

const json = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const scriptsIn = (text) => [...String(text).matchAll(/hooks\/([\w-]+)\.mjs/g)].map((m) => m[1]);

/** Every script a wiring starts or the launcher runs, with where it was found. */
function everyScript() {
  const found = new Map();
  const add = (name, where) => found.set(name, found.get(name) || where);
  for (const [where, file] of [
    ["claude-code hooks.json", path.join(PLUGIN, "hooks", "hooks.json")],
    ["codex hooks.json", path.join(CODEX, "hooks", "hooks.json")],
  ]) {
    for (const groups of Object.values(json(file).hooks)) {
      for (const h of groups.flatMap((g) => g.hooks))
        for (const s of scriptsIn(h.command ?? h.args?.join(" "))) add(s, where);
    }
  }
  for (const event of Object.values(json(path.join(PLUGIN, "hooks", "hooks.generic.json")).events)) {
    for (const s of scriptsIn(event.command)) add(s, "hooks.generic.json");
  }
  for (const s of Object.values(RECORDERS).flat()) add(s, "RECORDERS");
  for (const s of Object.values(OFF_RECORDERS).flat()) add(s, "OFF_RECORDERS");
  for (const row of Object.values(WAITED).flat()) add(row.script, "WAITED");
  return found;
}

test("every script a wiring starts or the launcher runs is classified for an off session", () => {
  for (const [script, where] of everyScript()) {
    assert.ok(Object.hasOwn(OFF_RECORD_HOOKS, script), `classify ${script} in OFF_RECORD_HOOKS (found in ${where})`);
  }
  // The launcher's local rows are the only ones it starts while off.
  for (const row of Object.values(WAITED).flat()) {
    assert.equal(row.local === true, OFF_RECORD_HOOKS[row.script] === "local", row.script);
  }
  // What the launcher runs while off records the mark, or cleans up and sends nothing.
  for (const s of Object.values(OFF_RECORDERS).flat()) assert.notEqual(OFF_RECORD_HOOKS[s], "local", s);
  assert.deepEqual(OFF_RECORDERS.UserPromptSubmit, ["loom-run"]);
});

/** A session record that holds the session off from its start. */
function offFromStart({ home, sid }) {
  writeDurable(durablePath("sessions", sid, { env: { HOME: home } }), {
    ...newRecord({ session_id: sid }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
}

/** Every request was the ledger mark or an agent's token renewal, and the mark was sent. */
function onlyTheMark(requests, label) {
  for (const { op, raw } of requests) {
    if (op === "/oauth/token") continue;
    let body = {};
    try {
      body = JSON.parse(raw || "{}");
    } catch {
      /* not JSON: refused below */
    }
    assert.ok(offAllows(op, body), `${label}: ${op} sent while off: ${String(raw).slice(0, 300)}`);
    assert.equal(raw.includes("Fix f1"), false, `${label}: the prompt left in ${op}`);
  }
  const begin = requests.find((r) => r.op === "run.begin");
  assert.ok(begin, `${label}: the withheld begin was sent`);
  assert.equal(JSON.parse(begin.raw).goal, OFF_GOAL);
  assert.ok(
    requests.some((r) => r.op === "run.complete"),
    `${label}: the complete was sent: ${requests.map((r) => r.op)}`,
  );
}

test("every hook of both plugins sends only the ledger mark while off", async () => {
  const cc = await runSession({ seed: offFromStart, helper: false });
  onlyTheMark(cc.requests, "claude-code");
  assert.equal(cc.promptContext, "", "no recall or pointers while off");
  const codex = await runSession({ seed: offFromStart, codex: true, owned: false });
  onlyTheMark(codex.requests, "codex");
  // Codex cannot hold its Loom tools: every prompt tells the agent not to call them.
  assert.ok(codex.promptContext.includes(A_OFF), codex.promptContext);
});

test("an off session sends only the ledger mark with LOOM_SESSION_END_WAIT on", async () => {
  const cc = await runSession({ seed: offFromStart, helper: false, env: { LOOM_SESSION_END_WAIT: "on" } });
  onlyTheMark(cc.requests, "claude-code, end in the hook");
});

test("an off-record prompt sends nothing it typed, from the prompt on", async () => {
  const cc = await runSession({ helper: false, prompt: "loom: off-record\nFix f1 in src/app.py." });
  const at = cc.requests.findIndex((r) => r.op === "run.begin");
  assert.ok(at >= 0);
  onlyTheMark(cc.requests.slice(at), "claude-code after the switch");
  const codex = await runSession({ codex: true, owned: false, prompt: "loom: off-record\nFix f1 in src/app.py." });
  const cat = codex.requests.findIndex((r) => r.op === "run.begin");
  onlyTheMark(codex.requests.slice(cat), "codex after the switch");
  assert.ok(codex.promptContext.startsWith(agentLine("T-OFF")), codex.promptContext);
});

/** Run the Codex plugin's switch hook on `prompt` in a fresh home. */
function codexSwitch(t, prompt) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-codex-switch-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return new Promise((resolve) => {
    const child = spawn(
      process.execPath,
      [path.join(CODEX, "hooks", "loom-session-switch.mjs"), "UserPromptSubmit", "codex"],
      {
        cwd: dir,
        env: hostEnv({
          PATH: process.env.PATH,
          HOME: dir,
          TMPDIR: dir,
          LOOM_BASE_URL: "http://127.0.0.1:9",
          LOOM_API_KEY: TOKEN,
        }),
      },
    );
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", () => resolve(out ? JSON.parse(out).hookSpecificOutput.additionalContext : ""));
    child.stdin.end(JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: "cx1", cwd: dir, prompt }));
  });
}

test("codex switch output pins both leads", async (t) => {
  const tOff = confirmationText("T-OFF", { client: "codex", holdsMcp: false });
  const only = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
  const first = "Start your reply with this line, word for word, then answer the rest of the prompt: ";
  assert.equal(await codexSwitch(t, "loom: off-record"), `${agentLine("T-OFF")}\n${only}${tOff}`);
  assert.equal(await codexSwitch(t, "loom: off-record\nfix the bug"), `${agentLine("T-OFF")}\n${first}${tOff}`);
  assert.equal(
    await codexSwitch(t, "loom: no-recall fix the bug"),
    `${agentLine("T-NR")}\n${first}${confirmationText("T-NR")}`,
  );
  assert.equal(await codexSwitch(t, "loom: help"), `${only}${confirmationText("T-HELP", { state: "on the record" })}`);
  assert.equal(await codexSwitch(t, "fix the bug"), "");
});

/** A fake server that records every request. */
async function recorder(t) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      requests.push({ url: req.url, raw });
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return { url: `http://127.0.0.1:${server.address().port}`, requests };
}

function startHook(dir, url, payload, client = []) {
  return new Promise((resolve) => {
    const child = spawn(
      process.execPath,
      [path.join(PLUGIN, "hooks", "loom-session-start.mjs"), "SessionStart", ...client],
      {
        cwd: dir,
        env: hostEnv({ PATH: process.env.PATH, HOME: dir, TMPDIR: dir, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }),
      },
    );
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", () => resolve(out));
    child.stdin.end(JSON.stringify({ hook_event_name: "SessionStart", cwd: dir, ...payload }));
  });
}

test("clear carries off and sends nothing; a session that was on starts as usual", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-clear-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  switchesShown(dir);
  const loom = await recorder(t);
  const env = { HOME: dir };
  writeDurable(durablePath("sessions", "before", { env }), {
    ...newRecord({ session_id: "before" }, 1, "codex"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  // The client process's context file names the session it ran before the /clear.
  assert.ok(publishProject({ cwd: dir, session_id: "before" }, { client: processIdentity(process.pid), tmp: dir }));
  const out = await startHook(dir, loom.url, { session_id: "after", source: "clear" }, ["codex"]);
  assert.match(out, /still off the record after \/clear/);
  assert.match(out, /do not call Loom tools/);
  assert.deepEqual(loom.requests, [], "an off start sends nothing");
  const rec = readDurable(durablePath("sessions", "after", { env }));
  assert.equal(rec.value.off, true);
  assert.equal(rec.value.carried, "clear");
  // The context file now names the new session; it was on, so the next /clear starts on.
  writeDurable(durablePath("sessions", "after", { env }), { ...rec.value, off: false, spans: [[1, 2]] });
  const next = await startHook(dir, loom.url, { session_id: "third", source: "clear" }, ["codex"]);
  assert.doesNotMatch(next, /off the record/);
  assert.ok(loom.requests.length > 0, "an on start asks the server");
});

test("other session unaffected", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-other-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  switchesShown(dir);
  const loom = await recorder(t);
  writeDurable(durablePath("sessions", "off-one", { env: { HOME: dir } }), {
    ...newRecord({ session_id: "off-one" }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  const out = await startHook(dir, loom.url, { session_id: "on-one", source: "startup" });
  assert.doesNotMatch(out, /off the record/);
  assert.ok(loom.requests.length > 0);
});
