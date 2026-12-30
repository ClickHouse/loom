// The loom-code-note hook on real git checkouts: the script run as the host runs it, with
// a server that must see no request unless the test serves one.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { CANNOT_COMPARE, OFFER } from "../lib/code-note.mjs";
import { localChanges } from "../lib/code-policy.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-code-note.mjs", import.meta.url));
const NOWHERE = "0123456789abcdef0123456789abcdef01234567";
const NEWER = (file) =>
  `Loom: the lines for ${file} are from the indexed commit; you have a newer version. Go by your file, not these lines.`;

const LOOM_TOOL = "mcp__plugin_clickhouse-loom_loom__";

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
 * the payload fields of `over`. The test fails when the hook asks the server anything,
 * unless `serve(op, body)` gives the answers: `requests` then holds what was asked.
 */
async function session(t, serve) {
  const dir = temp(t, "loom-note-");
  const tmp = temp(t, "loom-note-tmp-");
  git(dir, "init", "-q", "-b", "main");
  write(dir, "a.py", "a = 1\n");
  const sha = commit(dir, "b.py", "b = 1\n");
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const op = req.url.replace("/v1/", "");
    let text = "";
    for await (const chunk of req) text += chunk;
    const body = JSON.parse(text || "{}");
    requests.push({ op, body, headers: req.headers });
    const answer = await serve?.(op, body);
    res.writeHead(answer?.status ?? 200, { "content-type": "application/json" });
    res.end(JSON.stringify(answer ?? {}));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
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

  async function run(event, payload, more = {}, args = []) {
    const child = spawn(process.execPath, [HOOK, event, ...args], { env: { ...env, ...more } });
    let out = "";
    child.stdout.on("data", (d) => {
      out += d;
    });
    child.stdin.end(JSON.stringify({ session_id: "s1", cwd: dir, ...payload }));
    assert.equal(await new Promise((r) => child.on("close", r)), 0);
    if (!serve) assert.deepEqual(requests, []);
    return out ? JSON.parse(out) : null;
  }
  const answered = (files, { body = {}, tool = "symbol", input = { name: "f" }, env: more, args, ...payload } = {}) => {
    const answer = { definitions: files.map((p) => ({ path: p })), ...body };
    const call = { tool_name: `${LOOM_TOOL}loom_code_${tool}`, tool_input: input };
    return run("PostToolUse", { ...call, tool_response: { structuredContent: answer }, ...payload }, more, args);
  };
  const ask = async (...args) => (await answered(...args))?.hookSpecificOutput.additionalContext ?? "";
  return { dir, tmp, env, entry, sha, seed, index, requests, answered, ask, compact: () => run("PreCompact", {}) };
}

/** The environment of a git that runs the shell command `status` before each `git status`,
 *  `grep` before each `git grep`, and the file that lists what it was called with. */
function slowGit(t, { status = ":", grep = ":" } = {}) {
  const bin = temp(t, "loom-note-bin-");
  const real = execFileSync("sh", ["-c", "command -v git"]).toString().trim();
  const calls = path.join(bin, "calls");
  const script = `#!/bin/sh\necho "$*" >> "${calls}"\ncase " $* " in *" status "*) ${status} ;; *" grep "*) ${grep} ;; esac\nexec "${real}" "$@"\n`;
  fs.writeFileSync(path.join(bin, "git"), script, { mode: 0o755 });
  return { env: { PATH: `${bin}${path.delimiter}${process.env.PATH}` }, calls };
}

/** What the hook keeps of the session in `tmp`, and the file that holds it. */
function keptState(tmp) {
  const [name] = fs.readdirSync(tmp).filter((file) => file.startsWith("loom-code-note-session-"));
  const file = path.join(tmp, name);
  return { file, state: JSON.parse(fs.readFileSync(file, "utf8")) };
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

test("a task briefing gets the line for the files it gives lines of", async (t) => {
  const { dir, ask } = await session(t);
  write(dir, "a.py", "a = 2\n");
  write(dir, "b.py", "b = 2\n");
  const pack = (source, context) => ask([], { tool: "context_pack", input: { task: "t" }, body: { source, context } });
  assert.equal(await pack("task", "# Task briefing: t\n\n## Related tests\n- a.py\n- b.py"), "");
  assert.equal(await pack("orientation", "- a.py:1-1 `a`"), "");
  assert.equal(
    await pack("task", "# Task briefing: t\n- a.py:1-1 `a`\n- `a` ← `b` (b.py:1)"),
    "Loom: the lines for a.py and b.py are from the indexed commit; you have newer versions of both. Go by your files, not these lines.",
  );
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
  const { env, calls } = slowGit(t, { status: "exec sleep 20" });
  write(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py"], { env }), CANNOT_COMPARE);
  await compact();
  assert.equal(await ask(["a.py"], { env }), "");
  const before = fs.readFileSync(calls, "utf8");
  assert.equal(await ask(["a.py"], { env, agent_id: "sub" }), "");
  assert.equal(fs.readFileSync(calls, "utf8"), before, "no git was started");
  // The pause over, one answer tries again; a status that ends clears the count.
  const { file, state } = keptState(tmp);
  fs.writeFileSync(file, JSON.stringify({ ...state, pausedUntil: Date.now() - 1 }));
  assert.equal(await ask(["a.py"]), NEWER("a.py"));
  const { slow, pausedUntil } = keptState(tmp).state;
  assert.deepEqual([slow, pausedUntil], [0, 0]);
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

const SEND = { LOOM_WORKING_TREE: "send" };
const callersOf = (...edges) => ({ tool: "callers", input: { name: "refresh" }, body: { edges } });
const UNCHANGED = { overlay: true, overlay_changes_known: true };
const NO_DIFFERENCE = (n) => `Loom checked this answer against the ${n} you changed: no difference.`;

test("with consent the question is asked once more with the edited files, and the answer adds the difference", async (t) => {
  const call = (path) => ({ path, line: 1, from_symbol: path, to_symbol: "auth::refresh" });
  const change = (word, path) => ({ change: word, path, line: 1, was_line: 0, caller: path, callee: "auth::refresh" });
  const overlay_changes = [change("removed", "a.py"), change("added", "b.py")];
  const { dir, requests, ask } = await session(t, () => ({ ...UNCHANGED, edges: [call("b.py")], overlay_changes }));
  git(dir, "remote", "add", "origin", "https://github.com/x/y.git");
  write(dir, "b.py", "refresh()\n");
  write(dir, "notes.txt", "refresh\n");
  fs.rmSync(path.join(dir, "a.py"));
  assert.equal(
    await ask([], { ...callersOf(call("a.py")), env: SEND }),
    "Loom checked this answer against the 2 files you changed. Added: b.py:1 calls refresh. Removed: the call at a.py:1.",
  );
  const [{ op, body, headers }] = requests;
  assert.equal(requests.length, 1);
  assert.equal(op, "code.callers");
  assert.deepEqual(body, {
    name: "refresh",
    org: "o",
    namespace: "code-x",
    working_files: { "b.py": "refresh()\n" },
    working_deleted: ["a.py"],
    include_per_item: "own",
  });
  assert.equal(headers["x-loom-repo"], `repo:${repoIdentity("https://github.com/x/y").id}`);
});

for (const [client, server, args] of [
  ["Claude Code", LOOM_TOOL, []],
  ["Codex", "mcp__loom__", ["codex"]],
]) {
  const routed = (op, input) => ({ tool_name: `${server}loom_op`, tool_input: { op, arguments: input } });

  test(`under ${client} an answer got through loom_op gets the line of the tool itself`, async (t) => {
    const { dir, ask } = await session(t);
    write(dir, "a.py", "a = 2\n");
    write(dir, "b.py", "b = refresh()\n");
    const input = { name: "refresh" };
    const list = { tool: "callees", input, body: { edges: [{ path: "a.py" }] }, args };
    const line = await ask([], { ...list, agent_id: "direct" });
    assert.ok(line.startsWith(`${NEWER("a.py")}\nLoom: 1 file you changed is not in this list: b.py.`), line);
    assert.equal(await ask([], { ...list, ...routed("code.callees", input), agent_id: "op" }), line);
    const cited = { body: { definitions: [], citations: [{ path: "a.py", line: 1 }] }, args };
    const text = { text: "a.py:1" };
    assert.equal(await ask([], { ...cited, tool: "verify_citations", input: text, agent_id: "cite" }), NEWER("a.py"));
    assert.equal(
      await ask([], { ...cited, ...routed("code_verify_citations", text), agent_id: "cite-op" }),
      NEWER("a.py"),
    );
    // The rules for an answer that gets no line read the op's own name and arguments.
    assert.equal(await ask([], { ...list, ...routed("code.callees", { ...input, namespace: "code-other" }) }), "");
    const documents = { body: { definitions: [], paths: ["a.py"] }, args };
    for (const op of ["code.repo.set_documents", "code.repo_set_documents"]) {
      assert.equal(await ask([], { ...documents, ...routed(op, { namespace: "code-x" }) }), "", op);
    }
  });

  test(`under ${client} a diagram and a rename plan got through loom_op get the line at the commit they name`, async (t) => {
    const { dir, sha, ask } = await session(t);
    const next = commit(dir, "a.py", "a = 2\n");
    const nodes = [{ path: "a.py", line: 1 }, { path: "src/" }, { path: "" }];
    for (const [op, input, body] of [
      ["code.diagram", { kind: "calls", name: "f" }, { edges: 1, node_index: nodes }],
      ["code.rename_plan", { name: "f", new_name: "g" }, { files: [{ path: "a.py", edits: 1 }] }],
    ]) {
      const at = (as_of) => ask([], { ...routed(op, input), body: { ...body, as_of }, args, agent_id: op });
      assert.equal(await at(next), "", `${op}: the cached entry is of an older commit`);
      assert.equal(await at(sha), NEWER("a.py (changed since the index)"), op);
      write(dir, "a.py", "a = 3\n");
      assert.equal(await at(next), NEWER("a.py"), op);
      write(dir, "a.py", "a = 2\n");
    }
  });

  test(`under ${client} a loom_op call that asks no code question prints and sends nothing`, async (t) => {
    const { dir, requests, answered } = await session(t, () => UNCHANGED);
    write(dir, "a.py", "a = 2\n");
    for (const tool_input of [
      { op: "memory.search", arguments: { query: "a" } },
      { arguments: { name: "f" } },
      { op: "code.callees", arguments: '{"name": "f"}' },
      undefined,
    ]) {
      const over = { tool_name: `${server}loom_op`, tool_input, args, env: SEND };
      assert.equal(await answered(["a.py"], over), null, JSON.stringify(tool_input));
    }
    assert.deepEqual(requests, []);
  });

  test(`under ${client} a question asked through loom_op is asked again with its own arguments`, async (t) => {
    const { dir, requests, ask } = await session(t, () => ({ ...UNCHANGED, edges: [{ path: "a.py", line: 1 }] }));
    write(dir, "a.py", "a = 2\n");
    const input = { name: "refresh", depth: 1 };
    const over = { ...routed("code_callees", input), body: { edges: [{ path: "a.py", line: 1 }] }, args, env: SEND };
    assert.equal(await ask([], over), NO_DIFFERENCE("1 file"));
    assert.deepEqual(
      requests.map(({ op, body }) => ({ op, body })),
      [
        {
          op: "code.callees",
          body: {
            ...input,
            org: "o",
            namespace: "code-x",
            working_files: { "a.py": "a = 2\n" },
            working_deleted: [],
            include_per_item: "own",
          },
        },
      ],
    );
  });
}

test("an answer that found nothing is checked too, and an outline only against its own file", async (t) => {
  const { dir, requests, ask } = await session(t, () => UNCHANGED);
  write(dir, "b.py", "def f(): pass\n");
  write(dir, "c.py", "c = 1\n");
  assert.equal(await ask([], { env: SEND }), NO_DIFFERENCE("2 files"));
  const outline = (file) => ask([], { tool: "outline", input: { path: file }, body: { path: file }, env: SEND });
  assert.equal(await outline("b.py"), NO_DIFFERENCE("1 file"));
  assert.deepEqual(Object.keys(requests[1].body.working_files), ["b.py"]);
  assert.equal(await outline("a.py"), "");
  assert.equal(await ask(["b.py"], { tool: "search", input: { query: "f" }, env: SEND }), NEWER("b.py"));
  assert.equal(await ask([], { input: { name: "f", presence: true }, env: SEND }), "");
  assert.equal(requests.length, 2);
});

test("a function only the edits define keeps the line for each changed file beside the calls of it", async (t) => {
  const missing = { abstain: true, abstain_code: "symbol_not_found", candidates: [], edges: [] };
  const call = { path: "b.py", line: 1, from_symbol: "b.py", to_symbol: "new::refresh" };
  const added = { change: "added", path: "b.py", line: 1, was_line: 0, caller: "b.py", callee: "new::refresh" };
  const answers = [{ edges: [] }, { edges: [call], overlay_changes: [added] }];
  const { dir, requests, ask } = await session(t, () => ({ ...UNCHANGED, ...answers.shift() }));
  write(dir, "new.py", "def refresh(): pass\n");
  const over = { ...callersOf(), body: missing, env: SEND };
  assert.equal(
    await ask([], over),
    "Loom: 1 file you changed is not in this list: new.py (new). Grep it for refresh before you rely on it.",
  );
  write(dir, "b.py", "refresh()\n");
  assert.equal(
    await ask([], over),
    "Loom checked this answer against the 2 files you changed. Added: b.py:1 calls refresh.\n" +
      "Loom: 2 files you changed are not in this list: b.py, new.py (new). Grep them for refresh before you rely on it.",
  );
  assert.equal(requests.length, 2);
});

test("a file the server did not read, one with a secret and one whose text moved on keep their note", async (t) => {
  const body = { definitions: [{ path: "a.py", symbol: "f", body: "a = 1" }] };
  const now = { definitions: [{ path: "a.py", symbol: "f", body: "a = 2" }] };
  const over = callersOf({ path: "a.py" }, { path: "b.py" }, { path: "config.py" });
  const unused = { ...over.body, overlay_unused: [{ path: "b.py", reason: "busy" }] };
  const answers = [unused, now];
  const { dir, requests, ask } = await session(t, () => ({ ...UNCHANGED, ...answers.shift() }));
  write(dir, "a.py", "a = 2\n");
  write(dir, "b.py", "b = 2\n");
  write(dir, "config.py", `TOKEN = "${["q7Rk2", "vXp9"].join("")}"\n`);
  assert.equal(
    await ask([], { ...over, env: SEND }),
    `${NO_DIFFERENCE("1 file")} Not checked: config.py (holds a secret), b.py (the server was busy).\n` +
      "Loom: the lines for b.py and config.py (new) are from the indexed commit; you have newer versions of both. Go by your files, not these lines.",
  );
  assert.deepEqual(Object.keys(requests[0].body.working_files).sort(), ["a.py", "b.py"]);
  fs.rmSync(path.join(dir, "config.py"));
  assert.equal(await ask([], { body, env: SEND }), NEWER("a.py"));
});

test("a definition the edits leave alone has no difference, though only the indexed body ends its last line", async (t) => {
  const f = (body) => ({ definitions: [{ path: "a.py", symbol: "f", body }] });
  const answers = [f("def f():\n    return 1"), f("def f():\n    return 2")];
  const { dir, ask } = await session(t, () => ({ ...UNCHANGED, ...answers.shift() }));
  write(dir, "a.py", "a = 2\n");
  const over = { body: f("def f():\n    return 1\n"), env: SEND };
  assert.equal(await ask([], over), NO_DIFFERENCE("1 file"));
  assert.equal(await ask([], over), NEWER("a.py"));
});

test("a row whose move the server does not list keeps the note of its file", async (t) => {
  const inherits = (path, line) => ({ edge_kind: "inherits", path, line, from_symbol: "b::Sub", to_symbol: "a::Base" });
  const site = (line) => ({ candidate_sites: { groups: [{ sites: [{ path: "b.py", line, caller: "b::main" }] }] } });
  const uses = [{ path: "b.py", line: 1 }];
  const answers = [];
  const { dir, ask } = await session(t, () => ({ ...UNCHANGED, ...answers.shift() }));
  write(dir, "b.py", "\nb = 1\n");
  const second = (now, over) => {
    answers.push(now);
    return ask([], { env: SEND, agent_id: `${answers.length}${JSON.stringify(now)}`, ...over });
  };
  const base = callersOf(inherits("b.py", 1));
  assert.equal(await second(base.body, base), NO_DIFFERENCE("1 file"));
  assert.equal(await second({ edges: [inherits("b.py", 2)] }, base), NEWER("b.py"), "a subclass that moved");
  assert.equal(await second({ edges: [] }, base), NEWER("b.py"), "a subclass that is gone");
  const may = { ...callersOf(), body: { edges: [], ...site(1) } };
  assert.equal(await second(site(2), may), NEWER("b.py"), "a call that may be of it");
  assert.equal(await second({ uses }, { body: { uses } }), NEWER("b.py"), "a block of the index in both answers");
  write(dir, "new.py", "class New(Base): pass\n");
  assert.equal(
    await second({ edges: [inherits("new.py", 1), inherits("b.py", 1)] }, base),
    "Loom: 1 file you changed is not in this list: new.py (new). Grep it for refresh before you rely on it.",
  );
});

test("a citation is named whole, and a line that holds a secret is left out with the note kept", async (t) => {
  const moved = (callee) => ({ overlay_changes: [{ change: "moved", path: "a.py", line: 4, was_line: 1, callee }] });
  const answers = [moved("auth::token::refresh"), moved(`TOKEN="${["q7Rk2", "vXp9"].join("")}"`)];
  const { dir, ask } = await session(t, () => ({ ...UNCHANGED, ...answers.shift() }));
  write(dir, "a.py", "a = 2\n");
  const over = { tool: "verify_citations", input: { citations: ["auth::token::refresh"] }, env: SEND };
  assert.equal(
    await ask(["a.py"], over),
    "Loom checked this answer against the 1 file you changed. Moved: auth::token::refresh is now at a.py:4.",
  );
  assert.equal(await ask(["a.py"], over), NEWER("a.py"));
});

test("changes the server knows only in part are said, and every file keeps its note", async (t) => {
  const moved = { change: "moved", path: "a.py", line: 2, was_line: 1, callee: "f" };
  const { dir, ask } = await session(t, () => ({ overlay: true, overlay_changes: [moved] }));
  write(dir, "a.py", "\na = 1\n");
  const line = "Loom checked this answer against the 1 file you changed. Moved: a.py:1 is now line 2.";
  assert.equal(await ask(["a.py"], { env: SEND }), `${line}\n${NEWER("a.py")}`);
  assert.equal(await ask([], { env: SEND }), line, "an answer that found nothing has no line to keep");
});

test("an older server, a refusal and a slow server leave the note, inside 2.5 seconds", async (t) => {
  const never = new Promise(() => {});
  const answers = [{}, { status: 403 }, { overlay: true }, never];
  const { dir, requests, ask } = await session(t, () => answers.shift());
  write(dir, "a.py", "a = 2\n");
  for (const agent_id of ["old", "refused", "uncompared"])
    assert.equal(await ask(["a.py"], { env: SEND, agent_id }), NEWER("a.py"), agent_id);
  const start = Date.now();
  assert.equal(await ask(["a.py"], { env: SEND, agent_id: "slow" }), NEWER("a.py"));
  // The hook's own stop, and the start of its process.
  assert.ok(Date.now() - start < 3_000, `${Date.now() - start} ms`);
  assert.equal(requests.length, 4, "no request is repeated");
});

test("the git calls for a request's headers count as its time, so a slow server leaves the note", {
  skip: process.platform === "win32",
}, async (t) => {
  const { dir, tmp, requests, ask } = await session(t, () => new Promise(() => {}));
  git(dir, "remote", "add", "origin", "https://github.com/x/y.git");
  write(dir, "a.py", "a = 2\n");
  // Charge two seconds when the headers ask for the branch. A real sleep can leave
  // a busy runner too little time even to start the request.
  const bound = path.join(tmp, "bound");
  const clock = path.join(tmp, "clock.cjs");
  fs.writeFileSync(
    clock,
    `const fs = require("node:fs");
const cp = require("node:child_process");
const { execFileSync } = cp;
let now = Date.now();
Date.now = () => now;
cp.execFileSync = (file, args, options) => {
  if (file === "git" && args[0] === "symbolic-ref") now += 2000;
  return execFileSync(file, args, options);
};
require("node:module").syncBuiltinESMExports();
const timeout = AbortSignal.timeout;
AbortSignal.timeout = (ms) => {
  fs.writeFileSync(${JSON.stringify(bound)}, String(ms));
  return timeout.call(AbortSignal, ms);
};`,
  );
  const env = { ...SEND, NODE_OPTIONS: `--require ${JSON.stringify(clock)}` };
  assert.equal(await ask(["a.py"], { env }), NEWER("a.py"));
  assert.equal(requests.length, 1, "the server was asked");
  assert.equal(fs.readFileSync(bound, "utf8"), "300", "the header lookup and the exit margin came out of 2400 ms");
});

test("a server slow to list what changed takes no line that git alone gives, and does not count as a slow git", {
  skip: process.platform === "win32",
}, async (t) => {
  // The list of what changed never comes, and once the server is asked `git status` does not
  // end: only a comparison made before that has a line.
  const { dir, tmp, requests, ask } = await session(t, (_, { as_of }) => {
    fs.writeFileSync(path.join(tmp, "asked"), "");
    return as_of ? new Promise(() => {}) : { as_of: NOWHERE };
  });
  write(dir, "a.py", "a = 2\n");
  const status = `[ ! -e "${path.join(tmp, "asked")}" ] || exec sleep 20`;
  const env = { ...SEND, ...slowGit(t, { status }).env };
  const body = { as_of: { commit: NOWHERE.slice(0, 9) } };
  assert.equal(await ask(["a.py"], { body, env }), `${NEWER("a.py")}\n${CANNOT_COMPARE}`);
  assert.deepEqual(
    requests.map(({ op, body: sent }) => [op, sent.as_of]),
    [
      ["code.changed_paths", ""],
      ["code.changed_paths", NOWHERE],
    ],
  );
  assert.equal(keptState(tmp).state.slow, 0);
});

test("a search for consent that does not end takes no line that git alone gives", {
  skip: process.platform === "win32",
}, async (t) => {
  const { dir, tmp, requests, ask } = await session(t, () => UNCHANGED);
  write(dir, "a.py", "a = 2\n");
  const env = { ...SEND, ...slowGit(t, { status: "sleep 1", grep: "exec sleep 20" }).env };
  assert.equal(await ask(["a.py"], { env }), NEWER("a.py"));
  assert.equal(keptState(tmp).state.slow, 0);
  assert.deepEqual(requests, []);
});

test("the settings of the repository are searched only where a changed file could go", {
  skip: process.platform === "win32",
}, async (t) => {
  const { dir, requests, ask } = await session(t, () => UNCHANGED);
  const { env: slow, calls } = slowGit(t);
  const env = { ...SEND, ...slow };
  const searched = () => / grep /.test(` ${fs.readFileSync(calls, "utf8").replaceAll("\n", " \n ")}`);
  const outline = (file) => ask([], { tool: "outline", input: { path: file }, body: { path: file }, env });
  assert.equal(await ask(["a.py"], { env }), "");
  write(dir, "notes.txt", "n\n");
  assert.equal(await ask(["a.py"], { env }), "");
  write(dir, "b.py", "b = 2\n");
  assert.equal(await outline("a.py"), "");
  assert.equal(searched(), false);
  assert.deepEqual(requests, []);
  assert.equal(await outline("b.py"), NO_DIFFERENCE("1 file"));
  assert.equal(searched(), true);
});

test("nothing is sent off the record, for a tracked setting, or for a file only the index changed", async (t) => {
  const { dir, requests, index, ask } = await session(t, () => UNCHANGED);
  write(dir, "a.py", "a = 2\n");
  assert.equal(await ask(["a.py"], { env: SEND, loom_off_record: true }), NEWER("a.py"));
  fs.mkdirSync(path.join(dir, "pkg", ".claude"), { recursive: true });
  write(dir, "pkg/.claude/settings.json", JSON.stringify({ env: SEND }));
  git(dir, "add", ".");
  assert.equal(await ask(["a.py"], { env: SEND, cwd: path.join(dir, "pkg") }), "Loom: older lines: a.py.");
  git(dir, "reset", "-q", "--hard");
  const newer = commit(dir, "b.py", "b = 2\n");
  git(dir, "reset", "-q", "--hard", "HEAD~1");
  index(newer);
  assert.match(await ask(["b.py"], { env: SEND }), /you have another version/);
  assert.deepEqual(requests, []);
});

test("the server names the commit of an answer the checkout does not hold", async (t) => {
  const serve = (op) => (op === "code.changed_paths" ? { as_of: NOWHERE, known: true, paths: [] } : UNCHANGED);
  const { dir, requests, ask } = await session(t, serve);
  write(dir, "a.py", "a = 2\n");
  const body = { as_of: { commit: NOWHERE.slice(0, 9) } };
  assert.equal(await ask(["a.py"], { body, env: SEND }), NO_DIFFERENCE("1 file"));
  assert.deepEqual(
    requests.map(({ op, body: sent }) => [op, sent.as_of]),
    [
      ["code.changed_paths", ""],
      ["code.changed_paths", NOWHERE],
      ["code.symbol", undefined],
    ],
  );
  const other = { as_of: { commit: "fedcba987" } };
  assert.equal(
    await ask(["a.py"], { body: other, env: SEND, agent_id: "other" }),
    `${NEWER("a.py")}\n${CANNOT_COMPARE}`,
  );
  assert.equal(requests.at(-1).op, "code.changed_paths");
});

test("the offer goes to the person once on a machine, and never to the agent", async (t) => {
  const { dir, answered } = await session(t);
  const plugin = { CLAUDE_PLUGIN_ROOT: "/plugin", CLAUDE_PLUGIN_OPTION_WORKING_TREE: "note" };
  write(dir, "notes.txt", "n\n");
  assert.equal((await answered(["notes.txt"], { env: plugin })).systemMessage, undefined, "no source file");
  write(dir, "a.py", "a = 2\n");
  assert.equal((await answered(["a.py"])).systemMessage, undefined, "a host with no plugin options");
  const chosen = { ...plugin, LOOM_WORKING_TREE: "note" };
  assert.equal((await answered(["a.py"], { env: chosen })).systemMessage, undefined);
  const { systemMessage, hookSpecificOutput } = await answered(["a.py"], { env: plugin });
  assert.equal(systemMessage, OFFER);
  assert.equal(hookSpecificOutput.additionalContext, "Loom: older lines: a.py.");
  assert.equal((await answered(["a.py"], { env: plugin })).systemMessage, undefined);
});

test("the offer and the option say what is sent, word for word", () => {
  assert.equal(
    OFFER,
    "Loom can answer code questions with your uncommitted edits. That sends the text of the source files you changed to your Loom server. To allow it, set `working_tree` to `send` in the plugin's options.",
  );
  const manifest = new URL("../.claude-plugin/plugin.json", import.meta.url);
  const option = JSON.parse(fs.readFileSync(manifest, "utf8")).userConfig.working_tree;
  assert.deepEqual([option.type, option.default], ["string", "note"]);
  assert.ok(
    option.description.startsWith(
      "Sends the text of the source files you changed to the Loom server this plugin is configured with, each time the agent asks a code question they affect. Up to 20 files and 1 MB. Files with a detected secret are skipped; that check is best effort. The server keeps the text in memory for up to an hour and writes none of it to its database. Answers that name your changed functions become part of the session, like any other answer.",
    ),
  );
});
