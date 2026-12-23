// The loom-code-note hook on real git checkouts: the script run as the host runs it, with
// a server that must see no request.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { CANNOT_COMPARE } from "../lib/code-note.mjs";
import { localChanges } from "../lib/code-policy.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-code-note.mjs", import.meta.url));
const NOWHERE = "0123456789abcdef0123456789abcdef01234567";
const NEWER = (file) =>
  `Loom: the lines for ${file} are from the indexed commit; you have a newer version. Go by your file, not these lines.`;

function git(dir, ...args) {
  const identity = ["-c", "user.email=t@t", "-c", "user.name=t"];
  return execFileSync("git", [...identity, ...args], { cwd: dir, stdio: ["ignore", "pipe", "ignore"] })
    .toString()
    .trim();
}

function temp(t, prefix) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const write = (dir, file, text) => fs.writeFileSync(path.join(dir, file), text);

function commit(dir, file, text) {
  write(dir, file, text);
  git(dir, "add", ".");
  git(dir, "commit", "-qm", file);
  return git(dir, "rev-parse", "HEAD");
}

/**
 * A checkout of a.py and b.py, indexed at its one commit unless `asOf` names another, and
 * `ask(files, over)`: what the hook adds to a code.symbol answer that names `files`, with
 * the payload fields of `over`. The test fails when the hook asks the server anything.
 */
async function session(t) {
  const dir = temp(t, "loom-note-");
  const tmp = temp(t, "loom-note-tmp-");
  git(dir, "init", "-q", "-b", "main");
  write(dir, "a.py", "a = 1\n");
  const sha = commit(dir, "b.py", "b = 1\n");
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    res.end("{}");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.address().port}`;
  const { PATH, HOME } = process.env;
  const env = hostEnv({ PATH, HOME, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: "t" });
  const entry = { indexed: true, org: "o", namespace: "code-x", repo: "x/y", branch: "main", prefixes: [] };
  const seed = (root, over) => {
    seedCache(root, tmp, { ...entry, ts: Date.now(), asOf: sha, ...over });
    placeCache(tmp, url, "t");
  };
  const index = (asOf) => seed(dir, { asOf });
  index(sha);

  async function run(event, payload, more = {}) {
    const child = spawn(process.execPath, [HOOK, event], { env: { ...env, ...more } });
    let out = "";
    child.stdout.on("data", (d) => {
      out += d;
    });
    child.stdin.end(JSON.stringify({ session_id: "s1", cwd: dir, ...payload }));
    assert.equal(await new Promise((r) => child.on("close", r)), 0);
    assert.deepEqual(requests, []);
    return out ? JSON.parse(out).hookSpecificOutput : null;
  }
  const ask = async (files, { body = {}, tool = "symbol", input = { name: "f" }, env: more, ...payload } = {}) => {
    const answer = { definitions: files.map((p) => ({ path: p })), ...body };
    const call = { tool_name: `mcp__plugin_clickhouse-loom_loom__loom_code_${tool}`, tool_input: input };
    const added = await run("PostToolUse", { ...call, tool_response: { structuredContent: answer }, ...payload }, more);
    return added?.additionalContext ?? "";
  };
  return { dir, tmp, env, entry, sha, seed, index, ask, compact: () => run("PreCompact", {}) };
}

test("an edited file gets the full line, then the short one, and the full one after a compaction", async (t) => {
  const { dir, ask, compact } = await session(t);
  assert.equal(await ask(["a.py", "b.py"]), "", "nothing differs");
  write(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py", "b.py"]), NEWER("a.py"));
  assert.equal(await ask(["a.py"]), "Loom: older lines: a.py.");
  assert.equal(await ask(["a.py"], { agent_id: "sub" }), NEWER("a.py"), "a subagent was told nothing");
  await compact();
  assert.equal(await ask(["a.py"]), NEWER("a.py"));
  assert.equal(await ask(["a.py"], { agent_id: "sub" }), NEWER("a.py"));
});

test("a list of callers names the changed files it lacks", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "b.py", "b = refresh()\n");
  write(dir, "new.py", "refresh()\n");
  fs.rmSync(path.join(dir, "a.py"));
  const over = { tool: "callers", input: { name: "Auth::refresh" }, body: { edges: [{ path: "a.py" }] } };
  assert.equal(
    await ask([], over),
    `${NEWER("a.py (deleted)")}\nLoom: 2 files you changed are not in this list: b.py, new.py (new). Grep them for refresh before you rely on it.`,
  );
});

test("an answer that holds no list is said to lack nothing", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "b.py", "b = refresh()\n");
  const lacks = /^Loom: 1 file you changed is not in this list: b\.py\./;
  const callers = { tool: "callers", input: { name: "refresh" } };
  assert.match(await ask([], { ...callers, body: { edges: [] } }), lacks);
  assert.equal(await ask([], { ...callers, body: { edges: [], ambiguous: true } }), "");
  const impact = (input) => ({ tool: "impact", input: { name: "refresh", ...input }, body: { impacted_symbols: [] } });
  assert.match(await ask([], impact({})), lacks);
  assert.equal(await ask([], impact({ summary_only: true })), "");
});

test("a file only an example, a caller or a grep by file names gets the line, one named without a line does not", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  const row = { path: "a.py", line: 1 };
  const only = (tool, body) => ask([], { tool, body, agent_id: tool });
  assert.equal(await only("examples", { examples: [row] }), NEWER("a.py"));
  assert.equal(await only("symbol", { lead: [{ path: "b.py", callers: { top: [row] } }] }), NEWER("a.py"));
  assert.equal(await only("grep", { matches: [], files: [row] }), NEWER("a.py"));
  assert.equal(await only("files", { files: [row] }), "");
  assert.equal(await only("history", { prs: [], paths: ["a.py"] }), "");
  assert.equal(await only("bisect_candidates", { candidates: [], paths: ["a.py"] }), "");
  assert.equal(await only("test_home", { candidates: [{ path: "a.py", score: 2 }] }), "");
});

test("an outline of a file the index does not hold gets no line", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  write(dir, "new.py", "a = 1\n");
  const outline = (path, body) => ask([], { tool: "outline", input: { path }, body: { path, entries: [], ...body } });
  assert.equal(await outline("new.py", { indexed: false }), "");
  assert.equal(await outline("a.py"), NEWER("a.py"));
});

test("compares with the answer's commit, not an older cached one", async (t) => {
  const { dir, sha, ask } = await session(t);
  const next = commit(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py"], { body: { as_of: { commit: next.slice(0, 9) } } }), "");
  assert.equal(
    await ask(["a.py"], { body: { as_of: { commit: sha.slice(0, 9) } } }),
    NEWER("a.py (changed since the index)"),
  );
});

test("an own commit in a checkout without the indexed commit is newer, an upstream one is not", async (t) => {
  const { dir, env, entry, index, ask } = await session(t);
  git(dir, "update-ref", "refs/remotes/origin/main", "HEAD");
  commit(dir, "a.py", "a = 2\n");
  index(NOWHERE);
  // The read shunt asked the server before; the hook takes that answer.
  const post = async () => ({ status: 200, body: { known: true, paths: ["b.py"] } });
  await withEnv(env, () => localChanges(dir, { ...entry, asOf: NOWHERE }, { post, tmp: env.TMPDIR }));
  assert.equal(await ask(["a.py"]), NEWER("a.py (changed since the index)"));
  assert.match(await ask(["b.py"]), /^Loom: the lines for b\.py are .* you have another version\./);
});

test("an unknown commit gives the compare line once, beside the line for an uncommitted change", async (t) => {
  const { dir, ask } = await session(t);
  const body = { as_of: { commit: NOWHERE.slice(0, 9) } };
  assert.equal(await ask(["b.py"], { body }), CANNOT_COMPARE);
  write(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py"], { body }), NEWER("a.py"));
});

test("own commits git cannot tell from upstream ones give the compare line", async (t) => {
  const { dir, ask } = await session(t);
  // Two tips with no commit in common, as in a shallow clone of both branches.
  git(dir, "checkout", "-q", "--orphan", "feature");
  commit(dir, "a.py", "a = 2\n");
  const other =
    "Loom: the lines for a.py are from the indexed commit; you have another version. Go by your file, not these lines.";
  assert.equal(await ask(["a.py"]), `${other}\n${CANNOT_COMPARE}`);
});

test("a git status that does not end gives the compare line once, and after two the next answer does not wait", {
  skip: process.platform === "win32",
}, async (t) => {
  const { dir, tmp, ask, compact } = await session(t);
  const bin = temp(t, "loom-note-bin-");
  const real = execFileSync("sh", ["-c", "command -v git"]).toString().trim();
  const calls = path.join(bin, "calls");
  const slow = `#!/bin/sh\necho "$*" >> "${calls}"\ncase " $* " in *" status "*) exec sleep 20 ;; esac\nexec "${real}" "$@"\n`;
  fs.writeFileSync(path.join(bin, "git"), slow, { mode: 0o755 });
  const env = { PATH: `${bin}${path.delimiter}${process.env.PATH}` };
  write(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py"], { env }), CANNOT_COMPARE);
  await compact();
  assert.equal(await ask(["a.py"], { env }), "");
  const before = fs.readFileSync(calls, "utf8");
  assert.equal(await ask(["a.py"], { env, agent_id: "sub" }), "");
  assert.equal(fs.readFileSync(calls, "utf8"), before, "no git was started");
  // The pause over, one answer tries again; a status that ends clears the count.
  const [state] = fs.readdirSync(tmp).filter((name) => name.startsWith("loom-code-note-session-"));
  const kept = () => JSON.parse(fs.readFileSync(path.join(tmp, state), "utf8"));
  fs.writeFileSync(path.join(tmp, state), JSON.stringify({ ...kept(), pausedUntil: Date.now() - 1 }));
  assert.equal(await ask(["a.py"]), NEWER("a.py"));
  assert.deepEqual([kept().slow, kept().pausedUntil], [0, 0]);
});

test("a call without a namespace is about the repository the session started in", async (t) => {
  const { dir, seed, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  const start = temp(t, "loom-note-start-");
  git(start, "init", "-q", "-b", "main");
  const env = { CLAUDE_PROJECT_DIR: start };
  assert.equal(await ask(["a.py"], { env }), "", "no lookup of it: nobody can tell");
  // Its last lookup counts at any age: the connection keeps the namespace it was given.
  seed(start, { namespace: "code-other", ts: 1 });
  assert.equal(await ask(["a.py"], { env }), "");
  assert.equal(await ask(["a.py"], { env, input: { name: "f", namespace: "code-x" } }), NEWER("a.py"));
  seed(start, { ts: 1 });
  assert.equal(await ask(["a.py"], { env }), "Loom: older lines: a.py.", "another checkout of the repository");
});

test("a call without a namespace gets nothing where the connection carries none", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  const env = { LOOM_MCP_CODE_SCOPE: "off" };
  assert.equal(await ask(["a.py"], { env }), "");
  assert.equal(await ask(["a.py"], { env, input: { name: "f", namespace: "code-x" } }), NEWER("a.py"));
});

test("an answer about another repository, commit or pull request gets nothing", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  for (const over of [
    { input: { name: "f", namespace: "code-other" } },
    { input: { name: "f", org: "other" } },
    { tool: "search", input: { query: "f", namespaces: ["code-other"] } },
    { tool: "search", input: { query: "f", repo_group: "g" } },
    { tool: "why", input: { path: "a.py", repo: "y/z" }, body: { path: "a.py", namespace: "code-other" } },
    { tool: "why", input: { path: "a.py", repo: "y/z" }, body: { path: "a.py", namespace: "" } },
    { input: { name: "f", at_commit: "abc1234" } },
    { tool: "blame_range", input: { path: "a.py", to_version: "26.3" }, body: { path: "a.py" } },
    { tool: "blame_range", input: { path: "a.py", to_sha: "abc1234" }, body: { path: "a.py" } },
    { input: { name: "f", pr_number: 7 } },
    { body: { source_basis: "only_readable" } },
    { body: { fanout: { namespaces: ["code-x", "code-other"] } } },
    { cwd: os.tmpdir() },
    { tool_response: { isError: true, content: [{ type: "text", text: "a.py" }] } },
  ]) {
    assert.equal(await ask(["a.py"], over), "", JSON.stringify(over));
  }
  for (const [agent_id, over] of Object.entries({
    symbol: { input: { name: "f", namespace: "code-x", org: "o" } },
    search: { input: { query: "f", namespaces: ["code-x"] } },
    callers: { input: { name: "f", repo_group: "g" }, body: { edges: [{ path: "a.py" }] } },
    why: { input: { path: "a.py", repo: "x/y" }, body: { path: "a.py", namespace: "code-x" } },
  })) {
    assert.equal(await ask(["a.py"], { tool: agent_id, agent_id, ...over }), NEWER("a.py"), agent_id);
  }
});
