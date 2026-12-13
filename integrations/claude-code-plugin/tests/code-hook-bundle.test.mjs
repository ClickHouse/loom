// The code hook on its own (integrations/code-hook, which
// scripts/codegen/agent_plugin_sync.py writes): a copy of the bundle, away
// from any plugin, loads every module, judges a Codex shell read and a Cursor
// Shell read in an indexed checkout, keeps each event with the bundle's own
// version, and its flusher posts the session's events to the server the hook
// resolved.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv } from "./host-env.mjs";
import { payload } from "./code-hook-entry.mjs";
import { CURSOR_ALLOW } from "../lib/allow-output.mjs";

/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

const BUNDLE = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "code-hook");
const BIG = Array.from({ length: 900 }, (_, i) => `int f${i}() { return ${i}; }`).join("\n") + "\n";

/** A copy of the bundle in a fresh directory; `cleanup` removes it. */
function bundleCopy() {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-")));
  fs.cpSync(BUNDLE, root, { recursive: true });
  return { root, cleanup: () => fs.rmSync(root, { recursive: true, force: true }) };
}

function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-repo-")));
  fs.mkdirSync(path.join(dir, "src"));
  fs.writeFileSync(path.join(dir, "src", "a.cpp"), BIG);
  const git = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir, stdio: "pipe" })
      .toString()
      .trim();
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  return { dir, head: git("rev-parse", "HEAD") };
}

async function stub(answers) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      seen.push({ url: req.url, body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answers[req.url] || {}));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `http://127.0.0.1:${server.address().port}`, seen, close: () => server.close() };
}

function run(entry, args, input, env) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [entry, ...args], { env: hostEnv(env), stdio: ["pipe", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (status) => resolve({ status, stdout, stderr }));
    child.stdin.end(JSON.stringify(input));
  });
}

test("every module of a copy of the bundle loads, and its version is the plugin's", () => {
  const { root, cleanup } = bundleCopy();
  try {
    const libs = [];
    const walk = (dir) => {
      for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
        const p = path.join(dir, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith(".mjs")) libs.push(p);
      }
    };
    walk(path.join(root, "lib"));
    assert.ok(libs.length > 10, "the bundle holds the hook's library");
    const script = `for (const f of ${JSON.stringify(libs.map((f) => pathToFileURL(f).href))}) await import(f);`;
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      encoding: "utf8",
      env: hostEnv({ PATH: process.env.PATH, HOME: root, TMPDIR: root }),
    });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
    const manifest = JSON.parse(fs.readFileSync(path.join(root, "code-hook.json"), "utf8"));
    const plugin = JSON.parse(
      fs.readFileSync(path.join(BUNDLE, "..", "claude-code-plugin", ".claude-plugin", "plugin.json"), "utf8"),
    );
    assert.deepEqual(manifest, { name: "loom-code-hook", version: plugin.version });
  } finally {
    cleanup();
  }
});

test("a copy of the bundle judges a Codex shell read, keeps its event and posts it", async () => {
  const { root, cleanup } = bundleCopy();
  const { dir, head } = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-tmp-")));
  const entries = [{ kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1 }];
  const server = await stub({
    "/v1/code.outline": { entries, total: 1, returned: 1, elided: 0, as_of: { commit: head } },
    "/v1/code.hook_events": { accepted: 1 },
  });
  try {
    seedCache(dir, tmp, {
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      prefixes: [],
      asOf: head,
    });
    placeCache(tmp, server.url, TOKEN);
    const env = { PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, LOOM_BASE_URL: server.url, LOOM_API_KEY: TOKEN };
    const entry = path.join(root, "hooks", "loom-code-shunt.mjs");
    const shell = (command) => ({
      tool_name: "shell",
      tool_input: { command: ["bash", "-lc", command] },
      cwd: dir,
      session_id: "cx",
      turn_id: "turn-1",
    });
    // The server takes no events yet: the spool keeps them.
    writeJsonFile(tmpStatePath("code-events-n1", server.url, { tmp }), { ts: Date.now() });
    const r = await run(entry, ["PreToolUse", "codex"], shell("cat src/a.cpp"), env);
    assert.equal(r.status, 0);
    assert.match(
      JSON.parse(r.stdout).hookSpecificOutput.permissionDecisionReason,
      /^Answered from the Loom code index at /,
    );
    const spool = fs.readdirSync(tmp).filter((n) => /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/.test(n));
    assert.equal(spool.length, 1);
    const line = JSON.parse(fs.readFileSync(path.join(tmp, spool[0]), "utf8"));
    const { version } = JSON.parse(fs.readFileSync(path.join(root, "code-hook.json"), "utf8"));
    assert.deepEqual(
      [line.client, line.session_id, line.hook_version, line.ev.decision, line.ev.tool],
      ["codex", "cx", version, "answered", "Bash:cat"],
    );
    // Once it does, the bundle's own flusher posts the session's events.
    fs.rmSync(tmpStatePath("code-events-n1", server.url, { tmp }));
    await run(entry, ["PreToolUse", "codex"], shell("sed -n '1,20p' src/a.cpp"), env);
    const posted = () => server.seen.filter((s) => s.url === "/v1/code.hook_events");
    for (let i = 0; i < 100 && !posted().length; i++) await new Promise((r) => setTimeout(r, 100));
    assert.equal(posted().length, 1);
    assert.deepEqual(
      posted()[0].body.events.map((e) => [e.decision, e.reason, e.tool]),
      [
        ["answered", "", "Bash:cat"],
        ["ran_locally", "targeted_span", "Bash:sed"],
      ],
    );
    assert.equal(posted()[0].body.client, "codex");
  } finally {
    server.close();
    cleanup();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("the bundle's flusher posts to the hook's server, whatever install a Claude Code session saved", async () => {
  const { root, cleanup } = bundleCopy();
  const { dir, head } = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-tmp-")));
  const entries = [{ kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1 }];
  const server = await stub({
    "/v1/code.outline": { entries, total: 1, returned: 1, elided: 0, as_of: { commit: head } },
    "/v1/code.hook_events": { accepted: 1 },
  });
  const other = await stub({ "/v1/code.hook_events": { accepted: 1 } });
  try {
    seedCache(dir, tmp, {
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      prefixes: [],
      asOf: head,
    });
    placeCache(tmp, server.url, TOKEN);
    // What a Claude Code session start saves for the agent's shell, keyed by the scripts' root.
    writeJsonFile(tmpStatePath("install", `${root}${path.sep}`, { tmp }), {
      url: other.url,
      mode: "memory",
      plugin: true,
    });
    const env = { PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, LOOM_BASE_URL: server.url, LOOM_API_KEY: TOKEN };
    const read = {
      hook_event_name: "PreToolUse",
      tool_name: "Read",
      tool_input: { file_path: path.join(dir, "src", "a.cpp") },
      cwd: dir,
      session_id: "cc",
      tool_use_id: "toolu_1",
    };
    const r = await run(path.join(root, "hooks", "loom-code-shunt.mjs"), ["PreToolUse", "claude-code"], read, env);
    assert.equal(JSON.parse(r.stdout).hookSpecificOutput.permissionDecision, "deny");
    const posted = () => server.seen.filter((s) => s.url === "/v1/code.hook_events");
    for (let i = 0; i < 100 && !posted().length; i++) await new Promise((r) => setTimeout(r, 100));
    assert.deepEqual(
      posted().map((p) => [p.body.client, p.body.session_id, p.body.events.map((e) => e.decision)]),
      [["claude-code", "cc", ["answered"]]],
    );
    assert.deepEqual(other.seen, []);
  } finally {
    server.close();
    other.close();
    cleanup();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a copy of the bundle judges Cursor's calls as Cursor starts it", async () => {
  const { root, cleanup } = bundleCopy();
  const { dir, head } = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-tmp-")));
  const entries = [{ kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1 }];
  const server = await stub({
    "/v1/code.outline": { entries, total: 1, returned: 1, elided: 0, as_of: { commit: head } },
  });
  try {
    seedCache(dir, tmp, {
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      prefixes: [],
      asOf: head,
    });
    placeCache(tmp, server.url, "t");
    writeJsonFile(tmpStatePath("code-events-n1", server.url, { tmp }), { ts: Date.now() });
    const env = { PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, LOOM_BASE_URL: server.url, LOOM_API_KEY: "t" };
    const entry = path.join(root, "hooks", "loom-code-shunt.mjs");
    // A Read is only observed; the same file read through Shell is refused with its declarations.
    const read = await run(entry, ["PreToolUse", "cursor"], payload("cursor", "read", dir), env);
    assert.deepEqual([read.status, read.stdout, read.stderr], [0, `${CURSOR_ALLOW}\n`, ""]);
    const shell = await run(entry, ["PreToolUse", "cursor"], payload("cursor", "shell", dir), env);
    assert.equal(shell.status, 0);
    const out = JSON.parse(shell.stdout);
    assert.equal(out.permission, "deny");
    assert.match(
      out.user_message,
      /^Answered from the Loom code index at [0-9a-f]{7} instead of running cat on src\/a\.cpp;/,
    );
    const spool = fs.readdirSync(tmp).filter((n) => /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/.test(n));
    const lines = fs
      .readFileSync(path.join(tmp, spool[0]), "utf8")
      .split("\n")
      .filter(Boolean)
      .map((l) => JSON.parse(l));
    const { version } = JSON.parse(fs.readFileSync(path.join(root, "code-hook.json"), "utf8"));
    assert.deepEqual(
      lines.map((l) => [l.client, l.hook_version, l.ev.tool, l.ev.decision, l.ev.reason]),
      [
        ["cursor", version, "Read", "observed", "refusal_unverified"],
        ["cursor", version, "Shell:cat", "answered", ""],
      ],
    );
  } finally {
    server.close();
    cleanup();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
