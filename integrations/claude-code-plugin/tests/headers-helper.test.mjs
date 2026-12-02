// The plugin's MCP block authenticates from the places its hooks do that
// reach the helper. The helper is run the way Claude Code runs it — as a
// process, stdout is one JSON object — under each token source and under none.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
process.env.LOOM_HOOK_NO_MAIN = "1";
import {
  checkoutScope,
  connectionScope,
  headersFor,
  helperProject,
  hookToken,
  loadingHeader,
} from "../bin/loom-mcp-headers.mjs";
import { instructionBlock } from "../lib/agent-instructions.mjs";
import { projectReceiptKey, publishProject, sessionProject } from "../lib/mcp-project.mjs";
import { sessionContextOn } from "../lib/plugin-options.mjs";
import { resolveServerUrl } from "../lib/loom-client.mjs";
import { cachePathFor, headerCarries, scopeHeader } from "../lib/repo-scope.mjs";
import { execSync } from "node:child_process";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const HELPER = fileURLToPath(new URL("../bin/loom-mcp-headers.mjs", import.meta.url));

// Hermetic: every test gets its own TMPDIR (which holds the repository
// cache), HOME and working directory, never the machine's or another
// test's, where a live session may have cached a code scope for the
// checkout the tests run from. The helper runs outside any checkout unless
// a test hands it one.
function sandbox() {
  const mk = (p) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), p)));
  return { tmp: mk("loom-headers-tmp-"), home: mk("loom-headers-home-"), cwd: mk("loom-headers-cwd-") };
}

// A helper that waits for a session context can take Node's start, three
// process queries of up to 1 s each (WMI on Windows) and the 1.5 s context wait.
const CONTEXT_WAIT_TIMEOUT_MS = 15000;

function run(env, box = sandbox(), { timeout = 5000 } = {}) {
  const out = execFileSync(process.execPath, [HELPER], {
    encoding: "utf8",
    env: hostEnv({ PATH: process.env.PATH, HOME: box.home, TMPDIR: box.tmp, LOOM_MCP_HOOK_WAIT_MS: "0", ...env }),
    cwd: box.cwd,
    timeout,
  });
  return { ...box, out, parsed: withoutCallHeaders(JSON.parse(out)) };
}

// Every answer declares the agent's tool calls; the tests compare the rest.
function withoutCallHeaders(parsed) {
  const { "X-Loom-Call-Origin": origin, "X-Loom-Caller-Type": caller, ...rest } = parsed;
  assert.deepEqual([origin, caller], ["tool", "agent"]);
  return rest;
}

test("headersFor: a bearer for a token, an empty object for none", () => {
  assert.deepEqual(headersFor("abc"), { Authorization: "Bearer abc" });
  assert.deepEqual(headersFor("  abc "), { Authorization: "Bearer abc" });
  assert.deepEqual(headersFor(""), {});
  assert.deepEqual(headersFor("   "), {});
  assert.deepEqual(headersFor(undefined), {});
});

test("LOOM_API_KEY wins", () => {
  const { parsed } = run({ LOOM_API_KEY: "env.tok" });
  assert.deepEqual(parsed, { Authorization: "Bearer env.tok" });
});

test("~/.loom/config.json token when the env var is unset", () => {
  const box = sandbox();
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(path.join(box.home, ".loom", "config.json"), JSON.stringify({ token: "cfg.tok", url: "https://x" }));
  assert.deepEqual(run({}, box).parsed, { Authorization: "Bearer cfg.tok" });
});

test("~/.loom/token file when neither env nor config names one", () => {
  const box = sandbox();
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(path.join(box.home, ".loom", "token"), "file.tok\n");
  assert.deepEqual(run({}, box).parsed, { Authorization: "Bearer file.tok" });
});

test("no token anywhere and no server to sign up with → no bearer (the server's 401 challenge is the symptom, not an empty bearer)", () => {
  const { parsed, out } = run({ LOOM_BASE_URL: "http://127.0.0.1:9" });
  assert.deepEqual(parsed, {});
  assert.equal(out.trim().split("\n").length, 1, "exactly one JSON line on stdout");
});

test("the plugin's .mcp.json uses the helper and the configured endpoint", () => {
  const block = JSON.parse(fs.readFileSync(fileURLToPath(new URL("../.mcp.json", import.meta.url)), "utf8"));
  const loom = block.mcpServers.loom;
  assert.equal(loom.type, "http");
  assert.equal(loom.url, "${user_config.server_url}");
  assert.equal(loom.headersHelper, 'node "${CLAUDE_PLUGIN_ROOT}/bin/loom-mcp-headers.mjs"');
  assert.equal(loom.headers, undefined, "no static header: the helper supplies it");
});

// ---- the connection names the checkout's code namespace ----

function gitRepo() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-scope-repo-"));
  execSync("git init -q && git remote add origin git@github.com:ClickHouse/example-private.git", { cwd: dir });
  return fs.realpathSync(dir);
}

test("headersFor: the scope header rides beside the bearer, only for an indexed entry", () => {
  const entry = { indexed: true, org: "clickhouse", namespace: "code-example-private" };
  assert.deepEqual(headersFor("abc", entry), {
    Authorization: "Bearer abc",
    "X-Loom-Code-Scope": "clickhouse/code-example-private",
  });
  assert.deepEqual(headersFor("abc", { indexed: false }), { Authorization: "Bearer abc" });
  assert.deepEqual(headersFor("abc", { indexed: false, unresolved: true }), { Authorization: "Bearer abc" });
  assert.deepEqual(headersFor("abc", null), { Authorization: "Bearer abc" });
  assert.deepEqual(scopeHeader({ indexed: true, org: "o" }), {}, "no namespace, no header");
});

test("the helper reads the shunt's cache for its session checkout and notes the scope it sent", async (t) => {
  // In process, with the client's identity given: a real process query can time
  // out on a slow runner (the e2e covers real clients).
  const repo = gitRepo();
  const { tmp } = sandbox();
  const client = { pid: 10, parent: 1, born: "client", name: "claude" };
  const project = { identity: client, session: "cache-session", cwd: repo };
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding";
  const names = ["LOOM_CLIENT", "CLAUDE_PLUGIN_ROOT", "CLAUDE_CODE_MCP_SERVER_URL", "CLAUDE_PLUGIN_OPTION_SERVER_URL"];
  const saved = Object.fromEntries(names.map((name) => [name, process.env[name]]));
  t.after(() => {
    for (const name of names) {
      if (saved[name] === undefined) delete process.env[name];
      else process.env[name] = saved[name];
    }
  });
  Object.assign(process.env, {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: endpoint,
  });
  delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
  const scopeFor = (context) => withTmpdir(tmp, () => connectionScope(context, { token: "env.tok", fixed: false }));
  const sent = { ts: Date.now(), indexed: true, org: "clickhouse", namespace: "code-example-private-26-5" };
  fs.writeFileSync(
    cachePathFor(repo, tmp, { serverUrl: "http://127.0.0.1:9", token: "env.tok" }),
    JSON.stringify(sent),
  );
  assert.deepEqual(scopeHeader(await scopeFor(project)), {
    "X-Loom-Code-Scope": "clickhouse/code-example-private-26-5",
  });
  // The note is the session's and this endpoint's: the SessionStart hook reads it there.
  assert.equal(headerCarries(projectReceiptKey(project, endpoint), sent, { tmp }), true);
  assert.equal(headerCarries(projectReceiptKey(project, `${endpoint}&mode=code`), sent, { tmp }), false);
  // A stale entry is not trusted, and the helper's own lookup reaches no server here: no scope.
  process.env.CLAUDE_CODE_MCP_SERVER_URL = "http://127.0.0.1:9/other/mcp?toolset=coding";
  fs.writeFileSync(
    cachePathFor(repo, tmp, { serverUrl: "http://127.0.0.1:9/other", token: "env.tok" }),
    JSON.stringify({ ...sent, ts: Date.now() - 11 * 60 * 1000 }),
  );
  assert.deepEqual(scopeHeader(await scopeFor(project)), {});
  // No context: no scope at all.
  assert.equal(await scopeFor(null), null);
});

test("the spawned helper sends the bearer alone with the scope off or no session context", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  assert.deepEqual(run({ LOOM_API_KEY: "env.tok", LOOM_MCP_CODE_SCOPE: "off" }, box).parsed, {
    Authorization: "Bearer env.tok",
  });
  assert.deepEqual(run({ LOOM_API_KEY: "env.tok" }, box).parsed, {
    Authorization: "Bearer env.tok",
  });
});

test("the helper scopes the session context's checkout, not the plugin checkout it runs in", async () => {
  // In process, with the client's identity given: a real process query can
  // time out on a slow runner, which leaves no scope (the e2e covers real clients).
  const project = gitRepo();
  const pluginCheckout = gitRepo();
  const { tmp } = sandbox();
  const client = { pid: 10, parent: 1, born: "client", name: "claude" };
  const entry = (namespace) => JSON.stringify({ ts: Date.now(), indexed: true, org: "clickhouse", namespace });
  const asked = { serverUrl: resolveServerUrl(), token: "env.tok" };
  fs.writeFileSync(cachePathFor(project, tmp, asked), entry("code-project"));
  fs.writeFileSync(cachePathFor(pluginCheckout, tmp, asked), entry("code-plugin"));
  publishProject({ cwd: project, session_id: "project" }, { pid: client.pid, identity: () => client, tmp });
  const context = await sessionProject({ pid: client.pid, identity: () => client, tmp, waitMs: 0 });
  assert.equal(context.cwd, project);
  const scope = await withTmpdir(tmp, () => checkoutScope(context.cwd, { token: "env.tok" }));
  assert.deepEqual(scopeHeader(scope), { "X-Loom-Code-Scope": "clickhouse/code-project" });
});

test("the spawned helper sends the bearer and loading header without a scope where none applies", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  const endpoint = "http://127.0.0.1:9/proxy/mcp?toolset=coding&schema_profile=plugin";
  const env = { LOOM_API_KEY: "env.tok", LOOM_MODE: "memory" };
  assert.deepEqual(run({ ...env, LOOM_MCP_CODE_SCOPE: "off", CLAUDE_CODE_MCP_SERVER_URL: endpoint }, box).parsed, {
    Authorization: "Bearer env.tok",
    "X-Loom-Tool-Loading": "on-demand",
  });
  assert.deepEqual(
    run({ ...env, LOOM_MODE: "code", CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=memory` }, box).parsed,
    { Authorization: "Bearer env.tok" },
  );
  assert.deepEqual(run({ ...env, CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/invalid" }, box).parsed, {});
});

test("without a session context the helper names no scope, not even code_repo's", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin";
  const asked = { serverUrl: "http://127.0.0.1:9", token: "env.tok" };
  fs.writeFileSync(
    cachePathFor("code-repo:o/named", box.tmp, asked),
    JSON.stringify({ ts: Date.now(), indexed: true, org: "o", namespace: "code-named" }),
  );
  const { parsed } = run(
    {
      LOOM_API_KEY: "env.tok",
      LOOM_CODE_REPO: "o/named",
      CLAUDE_PLUGIN_ROOT: "/plugin",
      CLAUDE_CODE_MCP_SERVER_URL: endpoint,
    },
    box,
    { timeout: CONTEXT_WAIT_TIMEOUT_MS },
  );
  assert.equal(parsed["X-Loom-Code-Scope"], undefined);
  assert.equal(parsed.Authorization, "Bearer env.tok");
});

test("the helper waits for a session context only where SessionStart publishes one", () => {
  const entry = {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin",
  };
  assert.equal(sessionContextOn(entry), true);
  assert.equal(sessionContextOn({ ...entry, LOOM_MCP_CODE_SCOPE: "off" }), false);
  assert.equal(sessionContextOn({ ...entry, LOOM_CLIENT: "cursor" }), false);
  assert.equal(
    sessionContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: `${entry.CLAUDE_CODE_MCP_SERVER_URL}&mode=memory` }),
    false,
  );
  // A hand-wired client: no plugin root and no plugin endpoint.
  assert.equal(sessionContextOn({ LOOM_CLIENT: "claude-code" }), false);
});

test("the helper waits LOOM_MCP_CONTEXT_WAIT_MS for a session context, and only where one is published", async () => {
  const entry = {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin",
  };
  const find = async ({ waitMs }) => ({ waitMs });
  assert.deepEqual(await helperProject({ env: entry, find }), { waitMs: 1500 });
  assert.deepEqual(await helperProject({ env: { ...entry, LOOM_MCP_CONTEXT_WAIT_MS: "250" }, find }), { waitMs: 250 });
  assert.deepEqual(await helperProject({ env: { ...entry, LOOM_MCP_CONTEXT_WAIT_MS: "-5" }, find }), { waitMs: 0 });
  assert.equal(await helperProject({ env: { ...entry, LOOM_MCP_CODE_SCOPE: "off" }, find }), null);
});

test("loadingHeader defers tools for the code-enabled plugin endpoint without a checkout", () => {
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding";
  const plugin = `${endpoint}&schema_profile=plugin`;
  const at = (url) => loadingHeader({ CLAUDE_CODE_MCP_SERVER_URL: url });
  const onDemand = { "X-Loom-Tool-Loading": "on-demand" };

  // Nothing asks for a first Loom call: the server then loads the pre-edit read
  // alone, and only where the connection carries the checkout's scope.
  assert.deepEqual(at(plugin), onDemand);
  assert.deepEqual(at(`${plugin}&mode=code`), onDemand);
  for (const url of [endpoint, `${endpoint}&schema_profile=compact`, `${plugin}&mode=memory`, `${plugin}#checkout`]) {
    assert.deepEqual(at(url), {});
  }
  assert.deepEqual(loadingHeader({}), {});
  // The loading header alone: no wait for a session context.
  const env = { LOOM_API_KEY: "env.tok", CLAUDE_CODE_MCP_SERVER_URL: plugin, LOOM_MCP_CODE_SCOPE: "off" };
  assert.deepEqual(run(env, sandbox()).parsed, {
    Authorization: "Bearer env.tok",
    ...onDemand,
  });
});

test("a memory-only endpoint does not look up the repository", async () => {
  const { tmp } = sandbox();
  const repo = gitRepo();
  const calls = [];
  const post = async (op) => {
    calls.push(op);
    return null;
  };
  const endpoint = "http://127.0.0.1:9/proxy/mcp?toolset=coding&schema_profile=plugin";
  const env = { CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=memory`, LOOM_MODE: "code" };
  assert.equal(await withTmpdir(tmp, () => checkoutScope(repo, { env, token: "t", post })), null);
  assert.deepEqual(calls, []);
  const codeEnv = { CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=code`, LOOM_MODE: "memory" };
  await withTmpdir(tmp, () => checkoutScope(repo, { env: codeEnv, token: "t", post }));
  assert.deepEqual(calls, ["code.repos"]);
});

test("checkoutScope: cache miss → one bounded lookup that also fills the cache", async () => {
  const { tmp } = sandbox();
  const repo = gitRepo();
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op === "code.repos")
      return {
        repos: [
          {
            repo: "ClickHouse/example-private",
            org: "clickhouse",
            namespace: "code-example-private",
            branch: "master",
          },
        ],
      };
    return { path_prefixes: ["src/"], git_head: "abc", fast_tier_lag: 0 };
  };
  const entry = await withTmpdir(tmp, () => checkoutScope(repo, { token: "t", post }));
  assert.equal(entry.indexed, true);
  assert.equal(entry.namespace, "code-example-private");
  assert.equal(calls[0][0], "code.repos");
  assert.deepEqual(calls[0][1].repos, ["github.com/clickhouse/example-private"]);
  assert.equal(calls[0][1].consumer, "claude-code-mcp-headers");
  const cache = cachePathFor(repo, tmp, { token: "t" });
  assert.equal(JSON.parse(fs.readFileSync(cache, "utf8")).namespace, "code-example-private");
  // a lookup that does not answer: unresolved, no header, retried later
  const silent = gitRepo();
  const none = await withTmpdir(tmp, () => checkoutScope(silent, { token: "t", post: async () => null }));
  assert.deepEqual({ indexed: none.indexed, unresolved: none.unresolved }, { indexed: false, unresolved: true });
  assert.deepEqual(scopeHeader(none), {});
  // no token: nothing is asked
  assert.equal(
    await withTmpdir(tmp, () =>
      checkoutScope(silent, {
        token: "",
        post: async () => {
          throw new Error("must not call");
        },
      }),
    ),
    null,
  );
});

test("checkoutScope outside a checkout: LOOM_CODE_REPO names the repository and the scope header rides", async () => {
  const { tmp } = sandbox();
  const outside = fs.mkdtempSync(path.join(os.tmpdir(), "loom-no-checkout-"));
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op === "code.repos")
      return { repos: [{ repo: "ClickHouse/loom", org: "clickhouse", namespace: "code-loom", branch: "main" }] };
    return { path_prefixes: [], git_head: "abc", fast_tier_lag: 0 };
  };
  const env = { LOOM_CODE_REPO: "ClickHouse/loom" };
  const entry = await withTmpdir(tmp, () => checkoutScope(outside, { env, token: "t", post }));
  assert.equal(entry.namespace, "code-loom");
  assert.deepEqual(calls[0][1].repos, ["clickhouse/loom"]);
  assert.deepEqual(scopeHeader(entry), { "X-Loom-Code-Scope": "clickhouse/code-loom" });
  // nothing named and no checkout: no header, no lookup
  const none = await withTmpdir(tmp, () =>
    checkoutScope(outside, {
      env: {},
      token: "t",
      post: async () => {
        throw new Error("must not call");
      },
    }),
  );
  assert.equal(none, null);
});

// Claude Code connects the MCP entry while the SessionStart
// hook is still signing up; the helper signs up (or waits for the hook) and
// sends the bearer instead of `{}` → 401 → OAuth discovery → 404.
test("no token, sign-up reachable → the helper signs up and sends the bearer", async () => {
  const http = await import("node:http");
  const srv = http.createServer((req, res) => {
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ token: "fresh.tok", namespace: "agent-x", org: "dev", claim_code: "C" }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${srv.address().port}`;
  try {
    const box = sandbox();
    const { execFile } = await import("node:child_process");
    const out = await new Promise((resolve, reject) =>
      execFile(
        process.execPath,
        [HELPER],
        {
          encoding: "utf8",
          timeout: 10000,
          cwd: box.cwd,
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: box.home,
            TMPDIR: box.tmp,
            LOOM_BASE_URL: url,
            LOOM_MCP_CODE_SCOPE: "off",
            LOOM_MCP_HOOK_WAIT_MS: "0",
          }),
        },
        (e, so) => (e ? reject(e) : resolve(so)),
      ),
    );
    assert.deepEqual(withoutCallHeaders(JSON.parse(out)), { Authorization: "Bearer fresh.tok" });
    const cfg = JSON.parse(fs.readFileSync(path.join(box.home, ".loom", "config.json"), "utf8"));
    assert.equal(cfg.token, "fresh.tok");
  } finally {
    srv.close();
  }
});

// Claude Code gives a plugin's helper neither LOOM_API_KEY nor the install
// option: the SessionStart hook, which has them, saves the token, and the
// helper waits for it even when it knows the server to sign up with.
test("a known server and no token yet → the helper sends the token the hook saves and signs nobody up", async () => {
  const http = await import("node:http");
  let signups = 0;
  const srv = http.createServer((req, res) => {
    signups += 1;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ token: "stray.tok", namespace: "agent-x", org: "dev", claim_code: "C" }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const box = sandbox();
  try {
    const { execFile } = await import("node:child_process");
    const done = new Promise((resolve, reject) =>
      execFile(
        process.execPath,
        [HELPER],
        {
          encoding: "utf8",
          timeout: 10000,
          cwd: box.cwd,
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: box.home,
            TMPDIR: box.tmp,
            LOOM_BASE_URL: `http://127.0.0.1:${srv.address().port}`,
            LOOM_MCP_CODE_SCOPE: "off",
          }),
        },
        (e, so) => (e ? reject(e) : resolve(so)),
      ),
    );
    // The hook's save lands after the helper has started.
    await new Promise((r) => setTimeout(r, 400));
    fs.mkdirSync(path.join(box.home, ".loom"));
    fs.writeFileSync(path.join(box.home, ".loom", "config.json"), JSON.stringify({ token: "given.tok" }));
    assert.deepEqual(withoutCallHeaders(JSON.parse(await done)), { Authorization: "Bearer given.tok" });
    assert.equal(signups, 0);
  } finally {
    srv.close();
  }
});

test("LOOM_AUTO_SIGNUP=off keeps the helper from signing up", () => {
  const { parsed } = run({ LOOM_AUTO_SIGNUP: "off" });
  assert.deepEqual(parsed, {});
});

test("no token yet: the helper waits for the SessionStart hook's credential, and takes no server from it here", async () => {
  const env = {};
  let reads = 0;
  const read = () => (++reads < 3 ? {} : { token: "tok.en", url: "https://loom.team.example" });
  assert.equal(await hookToken({ env, read, pollMs: 1, waitMs: 1000 }), "tok.en");
  // Claude Code's helper takes its server from the endpoint; only Codex's fixed entry adopts the URL.
  assert.equal(env.LOOM_BASE_URL, undefined);
  const pinned = { LOOM_BASE_URL: "http://localhost:7777" };
  await hookToken({ env: pinned, read: () => ({ token: "t", url: "https://other" }), pollMs: 1 });
  assert.equal(pinned.LOOM_BASE_URL, "http://localhost:7777");
  assert.equal(await hookToken({ env: {}, read: () => ({}), pollMs: 1, waitMs: 5 }), "");
});

test("an agent never takes the token the SessionStart hook or a person saved", async () => {
  // The branch an MCP entry with no LOOM_BASE_URL takes (Codex's): the
  // helper would otherwise wait for config.json and adopt its token.
  const agent = { LOOM_CLIENT_ID: "ci", LOOM_WORKLOAD_TOKEN: "w" };
  assert.equal(await hookToken({ env: agent, read: () => ({ token: "personal.tok" }), waitMs: 0 }), "");
});
