// A resumed session's run continues the run its earlier begin answered: the
// first run.begin after the resume names that run as `parent_run`, so the
// reads the earlier run recorded are the resumed run's too.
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
import { parentRunOf, readRunState, writeRunBegun } from "../lib/run-hook.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";

// Each plugin's copy of the run hook, with the client its host names and the prefix of
// the run id the client asks for.
const HOSTS = [
  { client: "claude-code", prefix: "cc", plugin: ".." },
  { client: "codex", prefix: "cx", plugin: "../../codex-plugin" },
];
const runHook = (plugin) => fileURLToPath(new URL(`${plugin}/hooks/loom-run.mjs`, import.meta.url));
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;

/** The run state SessionEnd leaves: no longer begun, the id its begin answered kept. */
const ended = (sid, runId, tmp) => writeJsonFile(sessionStatePath("run", sid, { tmp }), { run_id: runId });

test("a resumed session continues the run its earlier begin answered, where that is another id", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-resume-run-"));
  const opts = { tmp, client: "claude-code", env: { HOME: os.homedir() } };
  ended("res-1", "r0a1b2c3", tmp);
  assert.equal(parentRunOf("res-1", opts), "r0a1b2c3");
  // The resumed session's first prompt keeps its begin beside the ended run's id.
  writeJsonFile(sessionStatePath("run", "res-1", { tmp }), { ...readRunState("res-1", tmp), attempted: true, at: 2 });
  assert.equal(parentRunOf("res-1", opts), "r0a1b2c3");
  // A run that is the id the begin asks for opens again: no link to itself.
  ended("res-2", "cc-res-2", tmp);
  assert.equal(parentRunOf("res-2", opts), "");
  // A run still begun (a compaction) and a session with no run state continue none.
  writeRunBegun("res-3", "r0d4e5f6", { tmp });
  assert.equal(parentRunOf("res-3", opts), "");
  assert.equal(parentRunOf("new-1", opts), "");
  // An id that is not well formed is not sent.
  ended("res-4", "not an id", tmp);
  assert.equal(parentRunOf("res-4", opts), "");
});

test("a resumed fork continues the run its own earlier begin answered, else its parent's", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-resume-fork-"));
  const env = { HOME: fs.mkdtempSync(path.join(os.tmpdir(), "loom-resume-fork-home-")) };
  const opts = { tmp, client: "claude-code", env };
  const fork = { ...newRecord({ session_id: "fork-1" }, 1, "claude-code"), parent: "par-1" };
  writeDurable(durablePath("sessions", "fork-1", { env }), fork);
  writeRunBegun("par-1", "r5a6b7c8", { tmp });
  // The fork's first begin names its parent's run.
  assert.equal(parentRunOf("fork-1", opts), "r5a6b7c8");
  // Its begin was answered another id, which continues the parent's run: its resume names that.
  ended("fork-1", "r9a8b7c6", tmp);
  assert.equal(parentRunOf("fork-1", opts), "r9a8b7c6");
  // A resume that asks the fork's own id opens it again, still under its parent's run.
  ended("fork-1", "cc-fork-1", tmp);
  assert.equal(parentRunOf("fork-1", opts), "r5a6b7c8");
});

for (const { client, prefix, plugin } of HOSTS) {
  test(`${client}: the resumed session's first prompt begins its run with the earlier run as parent_run`, async (t) => {
    const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-resume-begin-")));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    ended("res-5", "r9f8e7d6", dir);
    const begins = [];
    const server = http.createServer((req, res) => {
      let raw = "";
      req.on("data", (c) => (raw += c));
      req.on("end", () => {
        const body = JSON.parse(raw || "{}");
        if (req.url === "/v1/run.begin") begins.push(body);
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify(req.url === "/v1/run.begin" ? { run_id: "r1a2b3c4" } : {}));
      });
    });
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    t.after(() => {
      server.closeAllConnections();
      server.close();
    });
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      LOOM_API_KEY: TOKEN,
    });
    await new Promise((resolve) => {
      const child = spawn(process.execPath, [runHook(plugin), "UserPromptSubmit", client], { cwd: dir, env });
      child.on("close", resolve);
      child.stdin.end(
        JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: "res-5", prompt: "go on", cwd: dir }),
      );
    });
    assert.deepEqual(
      begins.map((b) => [b.run_id, b.parent_run]),
      [[`${prefix}-res-5`, "r9f8e7d6"]],
    );
    // The resumed run's id is the session's from now on.
    const state = readRunState("res-5", dir);
    assert.deepEqual([state.begun, state.run_id], [true, "r1a2b3c4"]);
  });
}
