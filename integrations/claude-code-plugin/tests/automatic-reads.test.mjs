// What the reads the plugins make on their own ask of per-item content
// (lib/automatic-reads.mjs), through the one transport, and the session rule: a
// session whose answer served per-item content sends nothing more on its own
// (lib/session-protection.mjs). tests/unit/test_plugin_automatic_reads.py checks
// the op lists against the server's census and every op the hook sources post.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  AUTOMATIC_READ_HEADERS,
  NO_FIELD,
  RENDERED_BLOCKS,
  automaticPerItemSetting,
  automaticRead,
  opOfUrl,
  perItemValue,
  perItemWord,
} from "../lib/automatic-reads.mjs";
import { attributeHook, requestJson } from "../lib/loom-client.mjs";
import { OFF_GOAL, offAllows } from "../lib/off-record-gate.mjs";
import {
  PROTECTED_LINE,
  PROTECTION_ENV,
  SHELL_ROOT_ENV,
  SessionProtectionUnavailable,
  UNKEPT_ROOT,
  bindProtectionAlias,
  createProtectionRoot,
  findProtectionAlias,
  protectSession,
  protectionKept,
  sessionIsProtected,
  sessionProtection,
  unkeptNotice,
} from "../lib/session-protection.mjs";
import { unsharedNotice } from "../lib/session-env.mjs";
import { A_OFF } from "../lib/session-switches.mjs";
import { hostEnv } from "./host-env.mjs";
import { runSession } from "./mode-session.mjs";

const POSIX = { skip: !protectionKept() };
const base = () => path.join(os.homedir(), ".loom", "session-protection", "v1");

/** A fetch that records each request and answers `answer(op)`. */
function recording(answer = () => ({})) {
  const sent = [];
  const fetchImpl = async (url, init) => {
    const op = new URL(url).pathname.replace(/^\/v1\//, "");
    sent.push({ op, headers: init.headers, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    return { status: 200, json: async () => answer(op) };
  };
  return { sent, fetchImpl };
}

/** Run `fn` with the environment's `vars` set, then put them back. */
async function withVars(vars, fn) {
  const before = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]));
  for (const [k, v] of Object.entries(vars)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  try {
    return await fn();
  } finally {
    for (const [k, v] of Object.entries(before)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
}

/** A fresh hook payload of its own session, in a directory that is no checkout. */
function hookPayload(extra = {}) {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "loom-automatic-"));
  return { session_id: `auto-${process.pid}-${Math.random().toString(36).slice(2)}`, cwd, ...extra };
}

/** Start a hook process's state for `payload`'s session, as a hook does, with no root
 *  another session named and no gate armed before. */
function startHookFor(payload) {
  delete process.env[PROTECTION_ENV];
  delete process.env.LOOM_GATE_OFF;
  return attributeHook(payload);
}

test("the setting is own by default; the environment, the config file and the plugin option set it in that order", () => {
  assert.deepEqual(automaticPerItemSetting({}, {}), { value: "own", source: "default" });
  assert.deepEqual(automaticPerItemSetting({ CLAUDE_PLUGIN_OPTION_AUTOMATIC_PER_ITEM: "true" }, {}), {
    value: true,
    source: "plugin option",
  });
  assert.deepEqual(
    automaticPerItemSetting({ CLAUDE_PLUGIN_OPTION_AUTOMATIC_PER_ITEM: "true" }, { automatic_per_item: "false" }),
    { value: false, source: "~/.loom/config.json" },
  );
  assert.deepEqual(automaticPerItemSetting({ LOOM_AUTOMATIC_PER_ITEM: "own" }, { automatic_per_item: "false" }), {
    value: "own",
    source: "LOOM_AUTOMATIC_PER_ITEM",
  });
  // A word that is none of the values is left to the next source.
  assert.deepEqual(automaticPerItemSetting({ LOOM_AUTOMATIC_PER_ITEM: "all" }, { automatic_per_item: "off" }), {
    value: false,
    source: "~/.loom/config.json",
  });
  assert.deepEqual(
    [perItemValue("ON"), perItemValue("no"), perItemValue(" own "), perItemValue(""), perItemValue("some")],
    [true, false, "own", null, null],
  );
  // The word alone, as its caller trimmed and lowered it.
  assert.deepEqual([perItemWord("on"), perItemWord("ON"), perItemWord(" own ")], [true, null, null]);
});

test("an automatic read carries the setting and the mark, a rendered block the mark alone, an op with no content neither", () => {
  assert.deepEqual(automaticRead("context.pack", { query: "q" }, "own"), {
    body: { query: "q", include_per_item: "own" },
    headers: { ...AUTOMATIC_READ_HEADERS },
  });
  assert.deepEqual(automaticRead("memory.list", { limit: 5 }, false).body, { limit: 5, include_per_item: false });
  // A body that names its own value keeps it.
  assert.deepEqual(automaticRead("memory.get", { include_per_item: false }, true).body, { include_per_item: false });
  for (const op of RENDERED_BLOCKS) {
    assert.deepEqual(automaticRead(op, { a: 1 }, true), { body: { a: 1 }, headers: { ...AUTOMATIC_READ_HEADERS } });
  }
  for (const op of NO_FIELD) assert.deepEqual(automaticRead(op, { a: 1 }, true), { body: { a: 1 }, headers: {} });
  // SessionStart's round-trip probe, a GET with no body, calls no op.
  assert.deepEqual(automaticRead("health", undefined, true), { body: undefined, headers: {} });
  // Not an op: the token exchange.
  assert.equal(opOfUrl("http://h/oauth/token"), "");
  assert.deepEqual(automaticRead(opOfUrl("http://h/oauth/token"), { a: 1 }, true), { body: { a: 1 }, headers: {} });
  assert.deepEqual(automaticRead(opOfUrl("http://h/v1/code.search?x=1"), { a: 1 }, true).body, {
    a: 1,
    include_per_item: true,
  });
});

// Before any hook payload is read: this process runs from no hooks/ directory.
test("a script the agent runs from its shell sends neither the field nor the mark", async () => {
  const { sent, fetchImpl } = recording();
  await requestJson("http://h/v1/context.pack", { body: { query: "q" }, fetchImpl });
  assert.deepEqual(sent[0].body, { query: "q" });
  assert.equal(sent[0].headers["x-loom-read"], undefined);
});

test(
  "a plugin script the agent runs flags the session its shell names when an answer served per-item content",
  POSIX,
  async (t) => {
    const seen = [];
    const server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => {
        const op = req.url.replace(/^\/v1\//, "");
        seen.push({ op, read: req.headers["x-loom-read"], body: JSON.parse(body || "null") });
        res.setHeader("content-type", "application/json");
        res.end(JSON.stringify(op === "run.active" ? { mirrored: true, runs: [] } : { rows: [] }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    t.after(() => server.close());
    const made = (prefix) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
    const script = fileURLToPath(new URL("../bin/loom-runs.mjs", import.meta.url));
    /** `loom-runs.mjs list` run from a shell whose environment holds `roots`, in `home`. */
    const listRuns = (home, roots) => {
      const env = hostEnv({
        PATH: process.env.PATH,
        HOME: home,
        TMPDIR: made("loom-script-tmp-"),
        LOOM_API_KEY: "t",
        LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
        LOOM_ORG: "acme",
        LOOM_NAMESPACE: "dev",
        LOOM_AUTO_SIGNUP: "off",
        ...roots,
      });
      return new Promise((resolve) =>
        execFile(process.execPath, [script, "list"], { cwd: home, env, timeout: 10000 }, resolve),
      );
    };
    // A Claude Code session's shell names its root: what the script prints lands in its transcript.
    const home = made("loom-script-home-");
    const root = createProtectionRoot({ base: path.join(home, ".loom", "session-protection", "v1") });
    await listRuns(home, { [PROTECTION_ENV]: root.id });
    assert.equal(sessionIsProtected(root), true);
    // The script's reads stay the agent's own: neither the field nor the mark.
    assert.ok(
      seen.some((r) => r.op === "run.active"),
      JSON.stringify(seen),
    );
    for (const r of seen) {
      assert.equal(r.read, undefined, r.op);
      assert.equal("include_per_item" in r.body, false, r.op);
    }
    // A shell that names no session has no state to flag, and none is made.
    const bare = made("loom-script-home-");
    await listRuns(bare, {});
    assert.equal(fs.existsSync(path.join(bare, ".loom", "session-protection")), false);
  },
);

test("the MCP headers helper looks the checkout up as the plugin's own read, in a flagged session too", async (t) => {
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      seen.push({ url: req.url, read: req.headers["x-loom-read"], body: JSON.parse(body || "null") });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ repos: [] }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const made = (prefix) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  const cwd = made("loom-automatic-checkout-");
  execFileSync("git", ["init", "-q"], { cwd });
  execFileSync("git", ["remote", "add", "origin", "https://github.com/acme/app.git"], { cwd });
  // The Codex copy: its entry is the fixed one, so the helper looks up the directory it runs in.
  const helper = fileURLToPath(new URL("../../codex-plugin/bin/loom-mcp-headers.mjs", import.meta.url));
  // A home and temp directory of its own each run, so no run reads another's cached lookup.
  const runHelper = (vars = {}) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: made("loom-automatic-home-"),
      TMPDIR: made("loom-automatic-tmp-"),
      LOOM_API_KEY: "t",
      LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      LOOM_MCP_CONTEXT_WAIT_MS: "0",
      LOOM_MCP_HOOK_WAIT_MS: "0",
      ...vars,
    });
    return new Promise((resolve, reject) =>
      execFile(process.execPath, [helper], { cwd, env, timeout: 10000 }, (e) => (e ? reject(e) : resolve())),
    );
  };
  const lookup = {
    url: "/v1/code.repos",
    read: "automatic",
    body: { consumer: "claude-code-mcp-headers", repos: ["github.com/acme/app"], include_per_item: "own" },
  };
  await runHelper();
  assert.deepEqual(seen, [lookup]);
  // Started from a flagged session's shell (a root that reads flagged), the helper still
  // looks the checkout up: its lookup serves the agent's connection, whose calls go on.
  await runHelper({ [PROTECTION_ENV]: UNKEPT_ROOT });
  assert.deepEqual(seen, [lookup, lookup]);
});

test("SessionStart's offer refresh asks its count-only plan as the plugin's own read, held in a flagged session", async (t) => {
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      seen.push({ url: req.url, read: req.headers["x-loom-read"], body: JSON.parse(body || "null") });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ scanned: { addable: 2 } }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const made = (prefix) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  const home = made("loom-automatic-home-");
  const cwd = made("loom-automatic-checkout-");
  const bare = made("loom-automatic-bare-");
  t.after(() => {
    for (const dir of [home, cwd, bare]) fs.rmSync(dir, { recursive: true, force: true });
  });
  const git = (dir, ...args) => execFileSync("git", args, { cwd: dir, stdio: "ignore" });
  git(bare, "init", "-q", "--bare");
  git(cwd, "init", "-q", "-b", "main");
  git(cwd, "remote", "add", "origin", "https://github.com/acme/app.git");
  // The remote's URL stays the repository's; git reaches the local one, which has no rules branch.
  git(cwd, "config", `url.${pathToFileURL(bare).href}.insteadOf`, "https://github.com/acme/app.git");
  fs.writeFileSync(path.join(cwd, "AGENTS.md"), "# Rules\n");
  git(cwd, "add", "-A");
  git(cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base");
  const job = path.join(home, "loom-instructions-offer-1-1.json");
  const bin = fileURLToPath(new URL("../bin/loom-instructions.mjs", import.meta.url));
  const refresh = (vars = {}) => {
    // The refresh reads and removes its job file first.
    fs.writeFileSync(job, JSON.stringify({ root: cwd, client: "claude-code" }));
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: home,
      TMPDIR: home,
      LOOM_AUTO_SIGNUP: "off",
      LOOM_API_KEY: "t",
      LOOM_ORG: "acme",
      LOOM_NAMESPACE: "dev",
      LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      LOOM_AUTOMATIC_PER_ITEM: "true",
      ...vars,
    });
    return new Promise((resolve, reject) =>
      execFile(process.execPath, [bin, "offer-refresh", job], { cwd: home, env, timeout: 20000 }, (e) =>
        e ? reject(e) : resolve(),
      ),
    );
  };
  // Started by a flagged session's start (a root that reads flagged), it is held as its hooks are.
  await refresh({ [PROTECTION_ENV]: UNKEPT_ROOT });
  assert.deepEqual(seen, []);
  await refresh();
  const plans = seen.filter((r) => r.url === "/v1/memory.instructions_plan");
  assert.equal(plans.length, 1, JSON.stringify(seen));
  assert.equal(plans[0].read, "automatic");
  assert.equal(plans[0].body.count_only, true);
  assert.equal("include_per_item" in plans[0].body, false);
});

test("a hook's requests carry the setting and the mark beside the toolset", async () => {
  startHookFor(hookPayload());
  for (const [setting, value] of [
    [undefined, "own"],
    ["false", false],
    ["true", true],
  ]) {
    await withVars({ LOOM_AUTOMATIC_PER_ITEM: setting, LOOM_TOOLSET: "coding" }, async () => {
      const { sent, fetchImpl } = recording();
      await requestJson("http://h/v1/context.pack", { body: { query: "q" }, fetchImpl });
      await requestJson("http://h/v1/memory.get", { body: { key: "k" }, fetchImpl });
      await requestJson("http://h/v1/decision.pr_block", { body: { pr_number: 3 }, fetchImpl });
      await requestJson("http://h/v1/run.progress", { body: { run_id: "r" }, fetchImpl });
      await requestJson("http://h/v1/health", { method: "GET", fetchImpl });
      const [pack, get, block, progress, health] = sent;
      assert.equal(pack.body.include_per_item, value);
      assert.equal(get.body.include_per_item, value);
      assert.equal(pack.headers["x-loom-read"], "automatic");
      assert.equal(pack.headers["x-loom-toolset"], "coding");
      assert.equal("include_per_item" in block.body, false);
      assert.equal(block.headers["x-loom-read"], "automatic");
      assert.deepEqual(progress.body, { run_id: "r" });
      assert.equal(progress.headers["x-loom-read"], undefined);
      assert.equal(health.headers["x-loom-read"], undefined);
    });
  }
});

test("an answer that carries only the caller's own rows leaves the session unflagged", POSIX, async () => {
  const payload = hookPayload();
  startHookFor(payload);
  const { sent, fetchImpl } = recording(() => ({ entries: [{ key: "mine" }] }));
  const res = await requestJson("http://h/v1/memory.list", { body: {}, fetchImpl });
  assert.equal(res.status, 200);
  assert.equal(sessionProtection("claude-code", payload.session_id).protected, false);
  await requestJson("http://h/v1/context.pack", { body: {}, fetchImpl });
  assert.equal(sent.length, 2);
});

test("a marked answer of an op that answers no content leaves the hook's session unflagged", POSIX, async () => {
  for (const op of NO_FIELD) {
    const payload = hookPayload();
    startHookFor(payload);
    const { sent, fetchImpl } = recording(() => ({ mirrored: true }));
    assert.equal((await requestJson(`http://h/v1/${op}`, { body: {}, fetchImpl })).status, 200);
    assert.equal(sessionProtection("claude-code", payload.session_id).protected, false, op);
    // The hooks' next read goes, and its marked answer flags the session.
    await requestJson("http://h/v1/context.pack", { body: {}, fetchImpl });
    assert.equal(sent.length, 2, op);
    assert.equal(sessionProtection("claude-code", payload.session_id).protected, true, op);
  }
});

test(
  "a mirrored answer flags the session before its hook reads it; then only the ledger mark goes",
  POSIX,
  async () => {
    const payload = hookPayload();
    startHookFor(payload);
    const { sent, fetchImpl } = recording((op) => (op === "context.pack" ? { mirrored: true, sections: [] } : {}));
    const res = await requestJson("http://h/v1/context.pack", { body: {}, fetchImpl });
    assert.deepEqual(res, { status: 200, body: { mirrored: true, sections: [] } });
    const { root, protected: flagged } = sessionProtection("claude-code", payload.session_id);
    assert.equal(flagged, true);
    // The processes the hook starts inherit the root and the gate.
    assert.equal(process.env[PROTECTION_ENV], root.id);
    assert.equal(process.env.LOOM_GATE_OFF, "protected");
    const held = await requestJson("http://h/v1/memory.set", { body: { key: "k", value: "v" }, fetchImpl });
    assert.equal(held.code, "SESSION_PROTECTED");
    const mark = { org: "acme", namespace: "dev", goal: OFF_GOAL, user_request: "", metadata: { off_record: true } };
    assert.ok(offAllows("run.begin", mark));
    assert.equal((await requestJson("http://h/v1/run.begin", { body: mark, fetchImpl })).status, 200);
    assert.deepEqual(
      sent.map((s) => s.op),
      ["context.pack", "run.begin"],
    );
  },
);

test(
  "a mirrored answer flags the session whose hook sent the request, though another hook began meanwhile",
  POSIX,
  async () => {
    const sender = hookPayload();
    const next = hookPayload();
    startHookFor(sender);
    const fetchImpl = async () => {
      // A process that serves many sessions attributes its next hook before the answer arrives.
      attributeHook(next);
      return { status: 200, json: async () => ({ mirrored: true, sections: [] }) };
    };
    await requestJson("http://h/v1/context.pack", { body: {}, fetchImpl });
    // By their aliases alone: the process's environment names the root just flagged.
    const flagged = (payload) => sessionProtection("claude-code", payload.session_id, { env: {} }).protected;
    assert.deepEqual([flagged(sender), flagged(next)], [true, false]);
  },
);

test("another process of a flagged session holds its sends from its next request", POSIX, async () => {
  const payload = hookPayload();
  startHookFor(payload);
  const { sent, fetchImpl } = recording();
  await requestJson("http://h/v1/memory.for_file", { body: {}, fetchImpl });
  // A subagent or a child flags the root the session shares.
  protectSession(sessionProtection("claude-code", payload.session_id).root ?? flagRootFor(payload));
  const held = await requestJson("http://h/v1/memory.for_file", { body: {}, fetchImpl });
  assert.equal(held.code, "SESSION_PROTECTED");
  assert.equal(sent.length, 1);
});

const CLIENT = new URL("../lib/loom-client.mjs", import.meta.url).href;

/** Run a hook of `payload`'s session in a process of its own, whose environment holds
 *  `roots` alone of the session rule's variables: attributeHook, then, where `answer`
 *  is given, an automatic read answered with it. `host` runs it as a host's process
 *  does (markHostProcess); `platform` stands in for the process's. Resolves to what
 *  the processes it starts get: {shell, root, gate}, SHELL_ROOT_ENV, PROTECTION_ENV and
 *  LOOM_GATE_OFF. */
function hookProcess(payload, roots, { answer = null, host = false, platform = "" } = {}) {
  // os.tmpdir() reads TEMP where the platform reads as Windows.
  const env = { ...process.env, ...(platform === "win32" && { TEMP: os.tmpdir() }) };
  for (const name of [PROTECTION_ENV, SHELL_ROOT_ENV, "LOOM_GATE_OFF"]) delete env[name];
  // Imported after the platform is set: the session rule reads it at each call.
  const script = `
    const [payload, answer, host, platform] = JSON.parse(process.argv[1]);
    if (platform) Object.defineProperty(process, "platform", { value: platform });
    const { attributeHook, markHostProcess, requestJson } = await import(${JSON.stringify(CLIENT)});
    if (host) markHostProcess();
    attributeHook(payload);
    const fetchImpl = async () => ({ status: 200, json: async () => answer });
    if (answer) await requestJson("http://h/v1/context.pack", { body: {}, fetchImpl });
    const { ${SHELL_ROOT_ENV}: shell, ${PROTECTION_ENV}: root, LOOM_GATE_OFF: gate } = process.env;
    process.stdout.write(JSON.stringify({ shell, root, gate }));
  `;
  const argv = ["--input-type=module", "-e", script, JSON.stringify([payload, answer, host, platform])];
  return new Promise((resolve, reject) =>
    execFile(process.execPath, argv, { env: { ...env, ...roots }, timeout: 20000 }, (e, out) =>
      e ? reject(e) : resolve(JSON.parse(out)),
    ),
  );
}

test("a hook whose host's environment names a flagged or unreadable root flags its session's own", POSIX, async () => {
  const payload = hookPayload();
  const own = createProtectionRoot({ base: base() });
  bindProtectionAlias(own, "claude-code", payload.session_id);
  const shell = createProtectionRoot({ base: base() });
  // A host started from a session's shell, its session resumed with a root of its own.
  const clean = await hookProcess(payload, { [PROTECTION_ENV]: shell.id });
  assert.deepEqual(clean, { shell: shell.id, root: own.id });
  assert.equal(sessionIsProtected(own), false);
  protectSession(shell);
  const flagged = await hookProcess(payload, { [PROTECTION_ENV]: shell.id });
  assert.deepEqual(flagged, { shell: shell.id, root: own.id, gate: "protected" });
  assert.equal(sessionIsProtected(own), true);
  // A shell whose state could not be kept.
  const other = hookPayload();
  const theirs = createProtectionRoot({ base: base() });
  bindProtectionAlias(theirs, "claude-code", other.session_id);
  await hookProcess(other, { [PROTECTION_ENV]: UNKEPT_ROOT });
  assert.equal(sessionIsProtected(theirs), true);
});

test("a host's process started from a flagged session's shell flags each session it serves", POSIX, async () => {
  const payload = hookPayload();
  const own = createProtectionRoot({ base: base() });
  bindProtectionAlias(own, "claude-code", payload.session_id);
  const shell = createProtectionRoot({ base: base() });
  protectSession(shell);
  const served = await hookProcess(payload, { [PROTECTION_ENV]: shell.id }, { host: true });
  assert.deepEqual(served, { shell: shell.id, root: own.id, gate: "protected" });
  assert.equal(sessionIsProtected(own), true);
});

test("where no root is kept, a Loom tool's answer holds the session's next hook process", async () => {
  const payload = hookPayload({
    hook_event_name: "PostToolUse",
    tool_name: "mcp__loom__loom_search",
    tool_response: '{"mirrored": true, "items": []}',
  });
  const windows = { platform: "win32" };
  assert.equal((await hookProcess(payload, {}, windows)).gate, "protected");
  // The session's Stop, in a process of its own, reads the hold the first one wrote.
  const stop = { session_id: payload.session_id, cwd: payload.cwd, hook_event_name: "Stop" };
  assert.equal((await hookProcess(stop, {}, windows)).gate, "protected");
  // No root was bound to it. On Windows itself the look for one refuses.
  if (!protectionKept())
    assert.throws(
      () => findProtectionAlias("claude-code", payload.session_id, { base: base() }),
      SessionProtectionUnavailable,
    );
  else assert.equal(findProtectionAlias("claude-code", payload.session_id, { base: base() }), undefined);
});

test("a session resumed from another session's shell flags that session whenever it is flagged", POSIX, async () => {
  /** A session with a root of its own, resumed from the shell of a session whose root is `shell`. */
  const resumed = (extra = {}) => {
    const payload = hookPayload(extra);
    const own = createProtectionRoot({ base: base() });
    bindProtectionAlias(own, "claude-code", payload.session_id);
    return { payload, own, shell: createProtectionRoot({ base: base() }) };
  };
  // Unflagged, it leaves the shell's session alone, and hands the shell's root on.
  const clean = resumed();
  assert.equal((await hookProcess(clean.payload, { [PROTECTION_ENV]: clean.shell.id })).shell, clean.shell.id);
  assert.equal(sessionIsProtected(clean.shell), false);
  // Flagged in an earlier life.
  const earlier = resumed();
  protectSession(earlier.own);
  await hookProcess(earlier.payload, { [PROTECTION_ENV]: earlier.shell.id });
  assert.equal(sessionIsProtected(earlier.shell), true);
  // A Loom tool's answer that carries the flag.
  const tool = resumed({
    hook_event_name: "PostToolUse",
    tool_name: "mcp__loom__loom_search",
    tool_response: '{"mirrored": true, "items": []}',
  });
  await hookProcess(tool.payload, { [PROTECTION_ENV]: tool.shell.id });
  assert.deepEqual([sessionIsProtected(tool.own), sessionIsProtected(tool.shell)], [true, true]);
  // An automatic read's answer that carries the flag, in the hook's process and in one it
  // started, which names the session's own root and the shell's.
  for (const named of [
    (r) => ({ [PROTECTION_ENV]: r.shell.id }),
    (r) => ({ [PROTECTION_ENV]: r.own.id, [SHELL_ROOT_ENV]: r.shell.id }),
  ]) {
    const read = resumed();
    await hookProcess(read.payload, named(read), { answer: { mirrored: true, sections: [] } });
    assert.deepEqual([sessionIsProtected(read.own), sessionIsProtected(read.shell)], [true, true]);
  }
});

/** A root bound to `payload`'s session, as its start binds one, named in the environment. */
function flagRootFor(payload) {
  const root = createProtectionRoot({ base: base() });
  bindProtectionAlias(root, "claude-code", payload.session_id);
  process.env[PROTECTION_ENV] = root.id;
  return root;
}

test("a mirrored answer whose flag cannot be kept is withheld", POSIX, async () => {
  const payload = hookPayload();
  startHookFor(payload);
  const { fetchImpl } = recording(() => ({ mirrored: true, entries: [{ key: "p" }] }));
  // No root can be made: the state directory is a file.
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-unkept-home-"));
  fs.writeFileSync(path.join(home, ".loom"), "");
  const res = await withVars({ HOME: home }, () => requestJson("http://h/v1/memory.list", { body: {}, fetchImpl }));
  assert.equal(res.status, 0);
  assert.equal(res.body, null);
  assert.equal(res.code, "PROTECTION_UNKEPT");
  assert.equal(process.env.LOOM_GATE_OFF, "protected");
});

test("a Loom tool's mirrored answer flags the session as its hook reads the payload", POSIX, async () => {
  for (const response of [
    [
      { type: "text", text: '{"mirrored": true}' },
      { type: "text", text: "Found 1 memory" },
    ],
    { content: [{ type: "text", text: "x" }], structuredContent: { mirrored: true, entries: [] } },
    '{"mirrored": true, "entries": []}',
    // A fetch or an op's text: the lines the server leads its JSON with, then the flag.
    [
      {
        type: "text",
        text: 'Searched acme/docs.\nCovers 2 of 2 sources.\n{"mirrored": true, "items": [{"source_uri": "doc-1"}]}',
      },
    ],
  ]) {
    const payload = hookPayload({
      hook_event_name: "PostToolUse",
      tool_name: "mcp__plugin_clickhouse-loom_loom__loom_search",
      tool_response: response,
    });
    startHookFor(payload);
    assert.equal(sessionProtection("claude-code", payload.session_id).protected, true, JSON.stringify(response));
    assert.equal(process.env.LOOM_GATE_OFF, "protected");
  }
  // Another tool's output, or a Loom answer whose text only quotes the word, flags nothing.
  for (const [tool, response] of [
    ["Bash", '{"mirrored": true}'],
    ["mcp__loom__loom_search", [{ type: "text", text: 'a note: "mirrored": true' }]],
    ["mcp__loom__loom_fetch", [{ type: "text", text: '{"items": [{"text": "{\\"mirrored\\": true}"}]}' }]],
  ]) {
    const payload = hookPayload({ hook_event_name: "PostToolUse", tool_name: tool, tool_response: response });
    startHookFor(payload);
    assert.equal(sessionProtection("claude-code", payload.session_id).protected, false, tool);
    assert.equal(process.env.LOOM_GATE_OFF, undefined);
  }
});

/** A seed that flags the session from its start: its root bound and flagged. */
function flaggedFrom(host) {
  return ({ home, sid }) => {
    const root = createProtectionRoot({ base: path.join(home, ".loom", "session-protection", "v1") });
    bindProtectionAlias(root, host, sid.toLowerCase());
    protectSession(root);
  };
}

/** Every request was the ledger mark, or an agent's token renewal. */
function onlyMarks(requests, label) {
  for (const { op, raw } of requests) {
    if (op === "/oauth/token") continue;
    assert.ok(offAllows(op, JSON.parse(raw || "{}")), `${label}: ${op} sent: ${String(raw).slice(0, 300)}`);
    assert.equal(raw.includes("Fix f1"), false, `${label}: the prompt left in ${op}`);
  }
}

test("each post a session makes on its own carries the setting, none true by default, the rendered blocks none", async () => {
  for (const [label, run] of [
    ["claude-code", {}],
    ["codex", { codex: true, owned: false }],
  ]) {
    for (const [setting, value] of [
      [undefined, "own"],
      ["false", false],
    ]) {
      const env = setting === undefined ? {} : { LOOM_AUTOMATIC_PER_ITEM: setting };
      const { requests } = await runSession({ ...run, helper: false, env });
      const reads = requests.filter((r) => r.read === "automatic");
      assert.ok(
        reads.some((r) => r.op === "context.pack"),
        `${label}: ${requests.map((r) => r.op)}`,
      );
      for (const r of requests) {
        if (r.op === "/oauth/token" || !r.raw) continue;
        const body = JSON.parse(r.raw);
        const label2 = `${label} ${setting}: ${r.op}`;
        if (NO_FIELD.has(r.op)) assert.equal("include_per_item" in body, false, label2);
        else if (RENDERED_BLOCKS.has(r.op)) {
          assert.equal("include_per_item" in body, false, label2);
          assert.equal(r.read, "automatic", label2);
        } else {
          assert.equal(body.include_per_item, value, label2);
          assert.equal(r.read, "automatic", label2);
        }
      }
    }
  }
});

test(
  "a session flagged from its start sends only the ledger mark, says so once, and leaves the agent's calls alone",
  POSIX,
  async () => {
    for (const [label, run] of [
      ["claude-code", { seed: flaggedFrom("claude-code") }],
      ["codex", { codex: true, owned: false, seed: flaggedFrom("codex") }],
    ]) {
      const session = await runSession({ ...run, helper: false });
      onlyMarks(session.requests, label);
      assert.ok(session.startText.includes(PROTECTED_LINE), `${label}: ${session.startText}`);
      // The agent is not told to stop calling Loom tools, as an off session's is.
      assert.equal(session.promptContexts.join("").includes(A_OFF), false, label);
    }
  },
);

/** A seed for a session with its own root, unflagged, resumed from the shell of a
 *  flagged session, whose root it names in `env`. */
function resumedFromFlagged(host, env) {
  return ({ home, sid }) => {
    const v1 = path.join(home, ".loom", "session-protection", "v1");
    bindProtectionAlias(createProtectionRoot({ base: v1 }), host, sid.toLowerCase());
    const shell = createProtectionRoot({ base: v1 });
    protectSession(shell);
    env[PROTECTION_ENV] = shell.id;
  };
}

test("a resume started from a flagged session's shell sends only the ledger mark and says so", POSIX, async () => {
  for (const [label, run, host] of [
    ["claude-code", {}, "claude-code"],
    ["codex", { codex: true, owned: false }, "codex"],
  ]) {
    const env = {};
    const session = await runSession({
      ...run,
      helper: false,
      source: "resume",
      env,
      seed: resumedFromFlagged(host, env),
    });
    onlyMarks(session.requests, label);
    assert.ok(session.startText.includes(PROTECTED_LINE), `${label}: ${session.startText}`);
  }
});

test("a Loom tool's mirrored answer stops the session's sends, and its next prompt says so once", POSIX, async () => {
  const loomCall = {
    tool: "mcp__loom__loom_search",
    input: { query: "f1" },
    response: [{ type: "text", text: '{"mirrored": true, "items": []}' }],
  };
  for (const [label, run] of [
    ["claude-code", {}],
    ["codex", { codex: true, owned: false }],
  ]) {
    const session = await runSession({ ...run, helper: false, loomCall, prompts: ["Fix f1.", "Now f2."] });
    // A prompt with no switch: under Codex the switch hook says the line.
    assert.ok(session.promptContexts[1].includes(PROTECTED_LINE), `${label}: ${session.promptContexts[1]}`);
    onlyMarks(session.rounds[1], label);
    const told = session.outputs.filter((o) => o.stdout.includes(PROTECTED_LINE));
    assert.equal(told.length, 1, `${label}: ${JSON.stringify(told)}`);
  }
});

test(
  "a prompt that is only a switch answers a flagged session with the line, which no later prompt says",
  POSIX,
  async () => {
    const loomCall = {
      tool: "mcp__loom__loom_search",
      input: { query: "f1" },
      response: [{ type: "text", text: '{"mirrored": true, "items": []}' }],
    };
    for (const [label, run] of [
      ["claude-code", {}],
      ["codex", { codex: true, owned: false }],
    ]) {
      const prompts = ["Fix f1.", "loom: save", "Now f2."];
      const session = await runSession({ ...run, helper: false, loomCall, prompts });
      const told = session.outputs.filter((o) => o.stdout.includes(PROTECTED_LINE));
      assert.equal(told.length, 1, `${label}: ${JSON.stringify(told)}`);
      assert.equal(told[0].event, "UserPromptSubmit", label);
      assert.equal(session.promptContexts[2].includes(PROTECTED_LINE), false, label);
    }
  },
);

/** A seed for a session whose state was bound long ago and never flagged, and no
 *  sweep since: the day's first start resumes it, and its sweep is due. */
function boundLongAgo(host) {
  return ({ home, sid }) => {
    const v1 = path.join(home, ".loom", "session-protection", "v1");
    const root = createProtectionRoot({ base: v1 });
    bindProtectionAlias(root, host, sid.toLowerCase());
    const old = new Date(Date.now() - 100 * 24 * 60 * 60 * 1000);
    const [alias] = fs.readdirSync(path.join(v1, "aliases"));
    for (const file of [path.join(v1, "aliases", alias), path.join(v1, root.id, "state")])
      fs.utimesSync(file, old, old);
  };
}

test(
  "the day's first start resumes a session bound long ago unflagged, and its sweep keeps the state",
  POSIX,
  async () => {
    for (const [label, run, host] of [
      ["claude-code", {}, "claude-code"],
      ["codex", { codex: true, owned: false }, "codex"],
    ]) {
      const session = await runSession({ ...run, helper: false, source: "resume", seed: boundLongAgo(host) });
      assert.equal(session.startText.includes(PROTECTED_LINE), false, `${label}: ${session.startText}`);
      const sent = session.rounds.flat().filter(({ op }) => op !== "/oauth/token");
      assert.ok(
        sent.some(({ op, raw }) => !offAllows(op, JSON.parse(raw || "{}"))),
        `${label}: ${sent.map((r) => r.op).join(" ")}`,
      );
    }
  },
);

test("a fork of a session its start cannot name is flagged before any read", POSIX, async () => {
  // Codex names a fork's source; a transcript that names no other session leaves its parent unknown.
  const session = await runSession({ codex: true, owned: false, helper: false, source: "fork" });
  onlyMarks(session.requests, "fork");
  assert.ok(session.startText.includes(PROTECTED_LINE), session.startText);
});

/** A seed whose session rule state the hooks can read but not bind an alias in. */
function aliasesUnwritable({ home }) {
  const aliases = path.join(home, ".loom", "session-protection", "v1", "aliases");
  fs.mkdirSync(aliases, { recursive: true, mode: 0o700 });
  fs.chmodSync(aliases, 0o500);
}

// A directory without write permission stops every user but root.
const UNWRITABLE = { skip: POSIX.skip || process.getuid?.() === 0 };

test("a session whose start cannot bind its alias sends only the ledger mark, and says why", UNWRITABLE, async () => {
  for (const [label, run] of [
    ["claude-code", {}],
    ["codex", { codex: true, owned: false }],
  ]) {
    const session = await runSession({ ...run, helper: false, seed: aliasesUnwritable });
    // The prompt's hooks, which the host starts without the start's environment, sent the mark.
    assert.ok(session.rounds.flat().length > 0, label);
    onlyMarks(session.requests, label);
    assert.ok(session.startText.includes(unkeptNotice(true).text), `${label}: ${session.startText}`);
  }
});

test("a start whose shell file cannot name its root says so once and flags nothing", POSIX, async () => {
  const envFile = path.join(os.homedir(), "missing", "env.sh");
  // Without the code hook's recording notice, which outranks the line.
  const session = await runSession({ helper: false, env: { CLAUDE_ENV_FILE: envFile, LOOM_SHUNT_REPORT: "off" } });
  assert.ok(session.startText.includes(unsharedNotice("s").text), session.startText);
  // The session's hooks still send what an unflagged session sends.
  const sent = session.rounds.flat().filter(({ op }) => op !== "/oauth/token");
  assert.ok(
    sent.some(({ op, raw }) => !offAllows(op, JSON.parse(raw || "{}"))),
    sent.map((r) => r.op).join(" "),
  );
});

test(
  "a primer that serves per-item content flags the session: it says so once and sends nothing more",
  POSIX,
  async () => {
    const session = await runSession({
      helper: false,
      env: { LOOM_AUTOMATIC_PER_ITEM: "true" },
      mirrored: ["context.pack"],
    });
    const pack = session.requests.find((r) => r.op === "context.pack");
    assert.equal(JSON.parse(pack.raw).include_per_item, true);
    // The start's other reads went beside the primer; from the first prompt on, only the mark.
    onlyMarks(session.rounds.flat(), "after the primer");
    // Once: at the start, or at the first prompt where a notice of the start came first.
    const told = session.outputs.filter((o) => o.stdout.includes(PROTECTED_LINE));
    assert.equal(told.length, 1, JSON.stringify(session.outputs));
  },
);
