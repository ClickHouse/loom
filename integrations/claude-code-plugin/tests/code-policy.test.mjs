// The code hook's policy in process: one call in, one verdict out, every
// judged read or search an event of the contract's closed sets, and the
// decision log written before the verdict returns. A throwaway git checkout,
// its repository entry seeded in the shared cache (no code.repos call) with
// the checkout's HEAD as the indexed commit, and a local server that answers
// what a refusal needs.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { DECISIONS, RAN_LOCALLY_REASONS, TOOL_RE, judge } from "../lib/code-policy.mjs";
import { mcpTool } from "../lib/adapters/claude-code.mjs";
import { judgeTracker } from "../lib/tracker-shunt.mjs";
import { parseBashBulkSegments, ghIssueSearchInCommand } from "../lib/shell-command.mjs";
import { cachePathFor, resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { tmpStatePath } from "../lib/tmp-state.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const BIG = Array.from({ length: 900 }, (_, i) => `int f${i}() { return ${i}; }`).join("\n") + "\n";
// The index's outline of src/a.cpp, read at the entry's indexed commit: it
// also lists the definition SYMBOL names, so a symbol answer is confirmed.
const OUTLINE = {
  "/v1/code.outline": (asOf) => ({
    entries: [
      { kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1, tier: "scip" },
      { kind: "function", qualified_name: "f899", signature: "int f899()", start_line: 900, end_line: 900 },
      { kind: "function", qualified_name: "DB::renameTempPartAndAdd", start_line: 7327, end_line: 7344 },
    ],
    total: 3,
    returned: 3,
    elided: 0,
    as_of: { commit: asOf },
  }),
};
const SYMBOL = {
  "/v1/code.symbol": {
    definitions: [{ path: "src/a.cpp", start_line: 7327, end_line: 7344, symbol: "DB::renameTempPartAndAdd" }],
  },
};
const TRACKER = { "/v1/tracker.duplicate_check": { verdict: "none", epistemic: "calibrated", items: [] } };

function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-")));
  const files = {
    "src/a.cpp": BIG,
    "src/small.cpp": "int x;\n",
    "src/a.h": "bool renameTempPartAndAdd(\n",
    "src/logo.png": BIG,
    "docs/big.md": BIG,
  };
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
    fs.writeFileSync(path.join(dir, rel), text);
  }
  const git = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir, stdio: "ignore" });
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  return dir;
}

const headOf = (dir) => execFileSync("git", ["rev-parse", "HEAD"], { cwd: dir }).toString().trim();

/** The hook's environment in a session of `tmp` against `url`: every Loom
 *  setting and plugin option of this process unset, `env` on top. */
function sessionVars(tmp, url, env = {}) {
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  return hostEnv({
    ...settings,
    TMPDIR: tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: "t",
    LOOM_SHUNT_REPORT: "off",
    ...env,
  });
}

/** `fn(ctx)` against a stub server, in a fresh checkout and TMPDIR whose
 *  repository entry (with `entry` on top) is seeded, with the hook's settings
 *  reset and `env` on top. An answer that is a function is called with the
 *  entry's indexed commit and the request body, and may return a promise. */
async function inSession(answers, env, fn, entry = {}) {
  const dir = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const asOf = entry.asOf ?? headOf(dir);
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
    });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      seen.push({ url: req.url, body });
      res.setHeader("content-type", "application/json");
      const answer = answers[req.url];
      Promise.resolve(typeof answer === "function" ? answer(asOf, body) : answer).then((a) =>
        res.end(JSON.stringify(a || {})),
      );
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  seedCache(dir, tmp, {
    ts: Date.now(),
    indexed: true,
    org: "o",
    namespace: "code-x",
    repo: "x/y",
    branch: "main",
    prefixes: [],
    fetchedAt: "",
    ...entry,
    asOf,
  });
  placeCache(tmp, url, "t");
  const vars = sessionVars(tmp, url, env);
  const log = () => {
    try {
      return fs.readFileSync(tmpStatePath("shunt-log", process.getuid?.() ?? "", { ext: ".log", tmp }), "utf8");
    } catch {
      return "";
    }
  };
  try {
    return await withEnv(vars, () => fn({ dir, seen, log }));
  } finally {
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const base = (dir) => ({ client: "claude-code", session_id: "s1", tool_use_id: "toolu_1", prompt_id: "", cwd: dir });
const readCall = (dir, rel, range = {}) => ({
  ...base(dir),
  tool: "Read",
  kind: "read",
  read: { path: path.join(dir, rel), ...range },
});
const grepCall = (dir, input) => ({
  ...base(dir),
  tool: "Grep",
  kind: "grep",
  grep: { pattern: input.pattern, path: input.path, output_mode: input.output_mode, input, wants_lines: !!input["-n"] },
});
const shellCall = (dir, command) => ({ ...base(dir), tool: "Bash", kind: "shell", shell: { command, cwd: dir } });
const ample = () => ({ deadline: Date.now() + 10000, segments: [], mcpTool });
const judgeShell = (call) => judge(call, { ...ample(), segments: parseBashBulkSegments(call.shell.command) });

/** Every event of `verdict` is one of the contract's. */
function assertContract(verdict) {
  for (const e of verdict.events) {
    assert.ok(DECISIONS.includes(e.decision), e.decision);
    if (e.decision === "ran_locally") assert.ok(RAN_LOCALLY_REASONS.includes(e.reason), e.reason);
    else assert.equal(e.reason, "");
    assert.match(e.tool, TOOL_RE);
    for (const n of [e.tokens, e.start_line, e.end_line]) assert.ok(Number.isInteger(n) && n >= 0);
  }
}

test("a whole-file read is refused with its declarations: one answered event, logged before the verdict returns", async () => {
  await inSession(OUTLINE, { LOOM_SHUNT_REPORT: "on" }, async ({ dir, seen, log }) => {
    const v = await judge(readCall(dir, "src/a.cpp"), ample());
    assert.equal(v.action, "deny");
    const sha = headOf(dir).slice(0, 7);
    assert.equal(
      v.text,
      `Answered from the Loom code index at ${sha} instead of running Read on src/a.cpp; this is the result, not an error.\n` +
        `src/a.cpp has 900 lines and is unchanged since ${sha}. Its declarations (lines, qualified name, header; ` +
        "functions, methods, classes and structs, not interfaces, type aliases, enums or constants):\n" +
        "1-1 f0 int f0()\n900-900 f899 int f899()\n" +
        'Read only the lines you need (a ranged read runs locally), or call loom_code_symbol name="<qualified name>" ' +
        'namespace="code-x" for one definition with its callers.\n' +
        "To run the original anyway, repeat the identical call once.",
    );
    assert.deepEqual(v.scope, { org: "o", namespace: "code-x" });
    assert.equal(v.events.length, 1);
    const [e] = v.events;
    assert.deepEqual(
      [e.decision, e.reason, e.tool, e.path, e.start_line, e.end_line],
      ["answered", "", "Read", "src/a.cpp", 1, 900],
    );
    assert.equal(e.tokens, Math.floor(BIG.length / 4) - Math.floor(v.text.length / 4));
    assertContract(v);
    assert.match(log(), /\thit\tRead\t/);
    // The flush is awaited: the row is posted by the time the verdict is back.
    const outcome = seen.find((s) => s.url === "/v1/code.outcome");
    assert.equal(outcome?.body.action, "shunt_hit");
  });
});

test("every call that runs names its reason from the contract", async () => {
  await inSession(
    { ...OUTLINE, ...SYMBOL },
    { LOOM_SHUNT_READ_CAP: "200" },
    async ({ dir, seen }) => {
      fs.appendFileSync(path.join(dir, "src/small.cpp"), "int y;\n");
      fs.appendFileSync(path.join(dir, "src/a.cpp"), "int y;\n");
      fs.writeFileSync(path.join(dir, "src/new.cpp"), BIG);
      const cases = [
        [readCall(dir, "docs/big.md"), "not_indexed"],
        [readCall(dir, "src/a.cpp", { offset: 10, limit: 20 }), "targeted_span"],
        [readCall(dir, "src/logo.png"), "binary"],
        [readCall(dir, "src/a.cpp"), "modified"],
        [readCall(dir, "src/new.cpp"), "untracked"],
        // A short file runs before any git call, changed or not.
        [readCall(dir, "src/small.cpp"), "under_max_lines"],
        [readCall(dir, "src/a.h"), "under_max_lines"],
        [grepCall(dir, { pattern: "f1", path: "docs" }), "not_indexed"],
        [grepCall(dir, { pattern: "f1", path: "src" }), "file_list_grep"],
        [grepCall(dir, { pattern: "f1", path: "src", output_mode: "content" }), "tree_content_grep"],
        [grepCall(dir, { pattern: "TODO", path: "src/a.h" }), "single_file_grep"],
        [grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/small.cpp" }), "modified"],
      ];
      for (const [call, reason] of cases) {
        const v = await judge(call, ample());
        assert.equal(v.action, "allow", reason);
        assert.deepEqual(
          v.events.map((e) => [e.decision, e.reason]),
          [["ran_locally", reason]],
        );
        assertContract(v);
      }
      assert.deepEqual(seen, [], "a call that runs asks the index nothing");
    },
    { prefixes: ["src/"] },
  );
});

test("an over-cap ranged read is refused twice per file per session, then runs as cap_spent", async () => {
  await inSession(OUTLINE, { LOOM_SHUNT_READ_CAP: "200" }, async ({ dir }) => {
    const verdicts = [];
    for (let i = 0; i < 3; i++)
      verdicts.push(await judge(readCall(dir, "src/a.cpp", { offset: 1, limit: 300 + i }), ample()));
    assert.deepEqual(
      verdicts.map((v) => [v.action, v.events[0].decision, v.events[0].reason]),
      [
        ["deny", "answered", ""],
        ["deny", "answered", ""],
        ["allow", "ran_locally", "cap_spent"],
      ],
    );
    assert.deepEqual([verdicts[0].events[0].start_line, verdicts[0].events[0].end_line], [1, 300]);
    assert.match(
      verdicts[0].text,
      /instead of running Read on src\/a\.cpp;.*\nLines 1-300 of src\/a\.cpp are 300 lines, over the 200-line read window, and the file is unchanged since [0-9a-f]{7}\. Their declarations .*\n1-1 f0 int f0\(\)\nRead only the lines you need, at most 200 at a time, or call loom_code_symbol/,
    );
    verdicts.forEach(assertContract);
  });
});

test("a command of several parts gives one event per read or search and is never refused", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen, log }) => {
    const v = await judgeShell(
      shellCall(dir, "cat src/small.cpp; cat src/a.cpp && grep -n renameTempPartAndAdd src/a.h"),
    );
    assert.equal(v.action, "allow");
    assert.deepEqual(
      v.events.map((e) => [e.tool, e.reason, e.path]),
      [
        ["Bash:cat", "under_max_lines", "src/small.cpp"],
        ["Bash:cat", "compound_command", "src/a.cpp"],
        ["Bash:grep", "compound_command", "src/a.h"],
      ],
    );
    assertContract(v);
    assert.equal(log().trim().split("\n").length, 3);
    assert.deepEqual(seen, [], "no lookup for a command that cannot be refused");
    // The same read alone is refused.
    assert.equal((await judgeShell(shellCall(dir, "cat src/a.cpp"))).action, "deny");
  });
});

test("a search's event names its own program, git grep as git-grep", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const v = await judgeShell(
      shellCall(dir, "git grep -n renameTempPartAndAdd src/a.h; rg renameTempPartAndAdd src; awk '/f1/' src/a.cpp"),
    );
    assert.deepEqual(
      v.events.map((e) => e.tool),
      ["Bash:git-grep", "Bash:rg", "Bash:awk"],
    );
    assertContract(v);
  });
});

test("a lookup the deadline leaves no time for is not made: the read or symbol grep runs, and is answered later", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const late = () => ({ deadline: Date.now() + 300, segments: [] });
    const read = readCall(dir, "src/a.cpp");
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    for (const call of [read, symbol]) {
      const v = await judge(call, late());
      assert.deepEqual([v.action, v.events.map((e) => e.reason)], ["allow", ["index_unanswered"]], call.tool);
    }
    assert.deepEqual(seen, []);
    // Neither the file's miss nor the symbol's one refusal is spent.
    assert.equal((await judge(read, ample())).action, "deny");
    const answered = await judge(symbol, ample());
    assert.equal(answered.action, "deny");
    assert.match(
      answered.text,
      /DB::renameTempPartAndAdd is defined at src\/a\.cpp:7327-7344 \(code-x\), unchanged since/,
    );
  });
});

test("a confirming outline the deadline leaves no time for is not made, and the symbol's answer is not spent", async () => {
  const deadline = Date.now() + 2500;
  let asked = 0;
  // The first code.symbol answers with 680 ms left: git still runs, and a
  // lookup, which needs 700 ms, does not.
  const symbol = () =>
    asked++
      ? SYMBOL["/v1/code.symbol"]
      : new Promise((r) => setTimeout(() => r(SYMBOL["/v1/code.symbol"]), deadline - 680 - Date.now()));
  await inSession({ ...OUTLINE, "/v1/code.symbol": symbol }, {}, async ({ dir, seen }) => {
    const grep = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const late = await judge(grep, { deadline, segments: [], mcpTool });
    assert.deepEqual([late.action, late.events.map((e) => e.reason)], ["allow", ["index_unanswered"]]);
    assert.deepEqual(
      seen.map((x) => x.url),
      ["/v1/code.symbol"],
    );
    const answered = await judge(grep, ample());
    assert.equal(answered.action, "deny");
    assert.match(answered.text, /DB::renameTempPartAndAdd is defined at src\/a\.cpp:7327-7344 /);
  });
});

test("a git call the deadline leaves under 50 ms for is skipped: the call runs as index_unanswered and asks nothing", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const starved = () => ({ deadline: Date.now() + 100, segments: [], mcpTool });
    const read = readCall(dir, "src/a.cpp");
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    for (const call of [read, symbol]) {
      const v = await judge(call, starved());
      assert.deepEqual([v.action, v.events.map((e) => e.reason)], ["allow", ["index_unanswered"]], call.tool);
    }
    assert.deepEqual(seen, []);
    assert.deepEqual(
      fs.readdirSync(process.env.TMPDIR).filter((n) => n.includes("code-local")),
      [],
      "a state the deadline cut short is not kept",
    );
    assert.equal((await judge(read, ample())).action, "deny");
  });
});

test("a repository lookup the cache cannot answer waits at most 2 s, whatever the resolve bound", async () => {
  // A cold lookup costs a judged call 2 s at most: past it the call runs
  // unjudged, with no event, and the lookup is recorded as unresolved, so the
  // next call within a minute waits for nothing.
  const dir = checkout();
  execFileSync("git", ["remote", "add", "origin", "git@github.com:x/y.git"], { cwd: dir });
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const seen = [];
  const server = http.createServer((req) => seen.push(req.url)); // never answers
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  const vars = sessionVars(tmp, url, { LOOM_SHUNT_RESOLVE_TIMEOUT_MS: "8000" });
  try {
    await withEnv(vars, async () => {
      const started = Date.now();
      const v = await judge(readCall(dir, "src/a.cpp"), ample());
      const ms = Date.now() - started;
      assert.deepEqual(v, { action: "allow", events: [] });
      assert.ok(ms >= 1900 && ms < 3000, `${ms} ms`);
      assert.deepEqual(seen, ["/v1/code.repos"]);
      const entry = JSON.parse(fs.readFileSync(cachePathFor(dir, tmp, { serverUrl: url, token: "t" }), "utf8"));
      assert.deepEqual([entry.indexed, entry.unresolved], [false, true]);
      const again = Date.now();
      assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
      assert.ok(Date.now() - again < 1000, "the unresolved entry is read from the cache");
      assert.equal(seen.length, 1);
    });
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a lookup the 2 s bound cut short does not stand for a hook that would wait longer", async () => {
  // code.repos answers in 3 s. The code hook gives up at 2 s and records the
  // lookup unresolved with that bound; a hook at the 8 s default (the blast
  // radius, the test gate) asks again instead of taking the entry for a minute.
  const dir = checkout();
  execFileSync("git", ["remote", "add", "origin", "git@github.com:x/y.git"], { cwd: dir });
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const seen = [];
  const listed = { repos: [{ repo: "x/y", org: "o", namespace: "code-x", branch: "main", readable: true }] };
  const server = http.createServer((req, res) => {
    seen.push(req.url);
    res.setHeader("content-type", "application/json");
    if (req.url === "/v1/code.repos") setTimeout(() => res.end(JSON.stringify(listed)), 3000);
    else res.end("{}");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  try {
    await withEnv(sessionVars(tmp, url), async () => {
      assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
      const cut = JSON.parse(fs.readFileSync(cachePathFor(dir, tmp, { serverUrl: url, token: "t" }), "utf8"));
      assert.deepEqual([cut.unresolved, cut.boundMs], [true, 2000]);
      const entry = await resolveIndexedRepo(dir);
      assert.deepEqual([entry.indexed, entry.namespace], [true, "code-x"]);
      assert.deepEqual(seen, ["/v1/code.repos", "/v1/code.repos", "/v1/code.index_status"]);
    });
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a one-file grep that asks for lines runs as content, and a symbol grep is answered once per session", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const lines = await judge(grepCall(dir, { pattern: "f1", path: "src/a.cpp", "-n": true }), ample());
    assert.equal(lines.action, "rewrite");
    assert.deepEqual(lines.input, { pattern: "f1", path: "src/a.cpp", "-n": true, output_mode: "content" });
    assert.deepEqual(
      lines.events.map((e) => e.reason),
      ["file_grep_lines"],
    );
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const first = await judge(symbol, ample());
    assert.equal(first.action, "deny");
    // The definition's file's outline confirms its lines at the indexed commit.
    assert.deepEqual(
      seen.map((x) => [x.url, x.body.path ?? x.body.name]),
      [
        ["/v1/code.symbol", "renameTempPartAndAdd"],
        ["/v1/code.outline", "src/a.cpp"],
      ],
    );
    const sha = headOf(dir).slice(0, 7);
    assert.equal(
      first.text,
      `Answered from the Loom code index at ${sha} instead of running Grep on src/a.h; this is the result, not an error.\n` +
        `"renameTempPartAndAdd" names a symbol. DB::renameTempPartAndAdd is defined at src/a.cpp:7327-7344 (code-x), ` +
        `unchanged since ${sha}.\n` +
        'For its callers call loom_code_symbol name="DB::renameTempPartAndAdd" namespace="code-x": its lead counts ' +
        "the callers and lists the first three; loom_code_callers for all or more hops.\n" +
        "To run the original anyway, repeat the identical call once.",
    );
    // The identical call again runs; another grep for the symbol, once its budget is spent, runs too.
    const again = await judge(symbol, ample());
    assert.deepEqual([again.action, again.events[0].reason], ["allow", "repeat_allowed"]);
    const other = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.cpp" }), ample());
    assert.deepEqual([other.action, other.events[0].reason], ["allow", "repeat_allowed"]);
  });
});

test("a symbol answer is confirmed by an outline that lists every definition kind, uncut", async () => {
  // The outline as the server builds it: only the kinds asked for (by default
  // functions, methods, classes and structs), and with a token budget only
  // the first entry, the rest elided.
  const declared = [
    { kind: "function", qualified_name: "f0", start_line: 1, end_line: 1 },
    { kind: "interface", qualified_name: "PartWriterOptions", start_line: 7000, end_line: 7010 },
    { kind: "function", qualified_name: "DB::renameTempPartAndAdd", start_line: 7327, end_line: 7344 },
  ];
  const outline = (asOf, { kinds = ["function", "method", "class", "struct"], token_budget: budget = 0 }) => {
    const listed = declared.filter((e) => kinds.includes(e.kind));
    const entries = budget ? listed.slice(0, 1) : listed;
    const elided = listed.length - entries.length;
    return { entries, total: listed.length, returned: entries.length, elided, as_of: { commit: asOf } };
  };
  // An interface, and a function past the cut of a budgeted outline.
  for (const { qualified_name: name, start_line, end_line } of declared.slice(1)) {
    const symbol = { definitions: [{ path: "src/a.cpp", start_line, end_line, symbol: name }] };
    await inSession({ "/v1/code.outline": outline, "/v1/code.symbol": symbol }, {}, async ({ dir, seen }) => {
      const pattern = name.split("::").pop();
      const v = await judge(grepCall(dir, { pattern, path: "src/a.h" }), ample());
      assert.equal(v.action, "deny", name);
      assert.match(v.text, new RegExp(`${name} is defined at src/a\\.cpp:${start_line}-${end_line} `));
      const [ask] = seen.filter((s) => s.url === "/v1/code.outline").map((s) => s.body);
      assert.equal(ask.token_budget, 0);
      assert.ok(ask.kinds.length <= 16 && ask.kinds.includes("interface"), ask.kinds.join(","));
    });
  }
});

test("a symbol answer in the compiler tier's spelling is confirmed by the parser's declaration at its lines", async () => {
  // The compiler tier scopes a file-local name under its file and names a
  // template member without its arguments; the outline lists the parser's names.
  const cases = [
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7344, "deny"],
    ["src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7344, "deny"],
    ["DB::Part::mergeParts", "DB::Part<Kind<int>>::mergeParts", 7327, 7344, "deny"],
    // Other lines, or another name, confirm nothing.
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7350, "allow"],
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartNames", 7327, 7344, "allow"],
  ];
  for (const [name, listedAs, start_line, end_line, action] of cases) {
    const outline = (asOf) => ({
      entries: [{ kind: "function", qualified_name: listedAs, start_line, end_line }],
      total: 1,
      returned: 1,
      elided: 0,
      as_of: { commit: asOf },
    });
    const symbol = { definitions: [{ path: "src/a.cpp", start_line: 7327, end_line: 7344, symbol: name }] };
    await inSession({ "/v1/code.outline": outline, "/v1/code.symbol": symbol }, {}, async ({ dir }) => {
      const pattern = name.split("::").pop();
      const v = await judge(grepCall(dir, { pattern, path: "src/a.h" }), ample());
      assert.deepEqual(
        [v.action, v.events.map((e) => e.reason)],
        [action, [action === "deny" ? "" : "index_unanswered"]],
        `${name} as ${listedAs} at ${start_line}-${end_line}`,
      );
      if (action === "deny") assert.match(v.text, /is defined at src\/a\.cpp:7327-7344 /);
    });
  }
});

test("a refused read runs when repeated, and so does another call's whole read of the file it answered", async () => {
  await inSession(OUTLINE, {}, async ({ dir, seen }) => {
    const read = readCall(dir, "src/a.cpp");
    assert.equal((await judge(read, ample())).action, "deny");
    const again = await judge(read, ample());
    assert.deepEqual(
      [again.action, again.events[0].decision, again.events[0].reason],
      ["allow", "ran_locally", "repeat_allowed"],
    );
    const cat = await judgeShell(shellCall(dir, "cat src/a.cpp"));
    assert.deepEqual([cat.action, cat.events[0].tool, cat.events[0].reason], ["allow", "Bash:cat", "repeat_allowed"]);
    assert.equal(seen.filter((s) => s.url === "/v1/code.outline").length, 1, "a repeat asks the index nothing");
    // A repeat of a file changed since the answer names the change.
    fs.appendFileSync(path.join(dir, "src/a.cpp"), "int y;\n");
    assert.equal((await judge(read, ample())).events[0].reason, "modified");
    // Another session has no answer to repeat.
    assert.equal((await judge({ ...read, session_id: "s2" }, ample())).events[0].reason, "modified");
  });
});

test("a shell read is refused with the program named; a symbol grep's answer names its definition's file unchanged", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const cat = await judgeShell(shellCall(dir, "cat src/a.cpp"));
    assert.equal(cat.action, "deny");
    assert.match(cat.text, /^Answered from the Loom code index at [0-9a-f]{7} instead of running cat on src\/a\.cpp;/);
    const rg = await judgeShell(shellCall(dir, "rg -n renameTempPartAndAdd src/a.h"));
    assert.match(rg.text ?? "", /instead of running rg on src\/a\.h;/);
  });
});

test("local-first, LOOM_CODE_SHUNT=off and git config loom.codeShunt record each read or search as shunt_off and ask nothing", async () => {
  const setups = [
    [{ LOOM_CODE_LOCAL_FIRST: "on" }, () => {}],
    [{ LOOM_CODE_SHUNT: "off" }, () => {}],
    [{}, (dir) => execFileSync("git", ["config", "loom.codeShunt", "off"], { cwd: dir })],
    [{}, (dir) => execFileSync("git", ["config", "loom.codeShunt", "local_first"], { cwd: dir })],
  ];
  for (const [env, setup] of setups) {
    await inSession({ ...OUTLINE, ...TRACKER }, env, async ({ dir, seen, log }) => {
      setup(dir);
      const v = await judge(readCall(dir, "src/a.cpp"), ample());
      assert.equal(v.action, "allow");
      assert.deepEqual(
        v.events.map((e) => [e.decision, e.reason, e.path, e.tokens > 0]),
        [["ran_locally", "shunt_off", "src/a.cpp", true]],
      );
      const lines = await judge(grepCall(dir, { pattern: "f1", path: "src/a.cpp", "-n": true }), ample());
      assert.deepEqual([lines.action, lines.events[0].reason], ["allow", "shunt_off"], "no rewrite either");
      const shell = await judgeShell(shellCall(dir, "cat src/a.cpp && grep -n renameTempPartAndAdd src/a.h"));
      assert.deepEqual(
        shell.events.map((e) => e.reason),
        ["shunt_off", "shunt_off"],
      );
      assert.equal(await judgeTracker(shellCall(dir, 'gh issue list --search "x"'), { query: "x" }, ample()), null);
      assert.deepEqual(seen, [], JSON.stringify(env));
      assert.match(log(), /\tpass\tRead\t\d+\t\tshunt_off\tsrc\/a\.cpp\t/);
    });
  }
  // With the hook off and no cached entry, nothing is looked up or recorded.
  await inSession(OUTLINE, { LOOM_CODE_SHUNT: "off" }, async ({ dir, seen, log }) => {
    fs.rmSync(
      path.join(
        process.env.TMPDIR,
        fs.readdirSync(process.env.TMPDIR).find((n) => n.startsWith("loom-shunt-")),
      ),
    );
    assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
    assert.deepEqual([seen, log()], [[], ""]);
  });
});

test("memory mode judges nothing, records nothing and asks nothing", async () => {
  await inSession(OUTLINE, { LOOM_MODE: "memory" }, async ({ dir, seen, log }) => {
    assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
    assert.equal(await judgeTracker(shellCall(dir, 'gh issue list --search "x"'), { query: "x" }, ample()), null);
    assert.deepEqual([seen, log()], [[], ""]);
  });
});

test("LOOM_SHUNT_GREP=off passes a symbol grep and LOOM_SHUNT_BASH=off a whole-file cat, recording and asking nothing", async () => {
  const cases = [
    [
      { LOOM_SHUNT_GREP: "off" },
      (dir) => judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample()),
    ],
    [{ LOOM_SHUNT_BASH: "off" }, (dir) => judgeShell(shellCall(dir, "cat src/a.cpp"))],
  ];
  for (const [env, run] of cases) {
    await inSession({ ...SYMBOL, ...OUTLINE }, env, async ({ dir, seen, log }) => {
      assert.deepEqual(await run(dir), { action: "allow", events: [] }, JSON.stringify(env));
      assert.deepEqual([seen, log()], [[], ""], JSON.stringify(env));
    });
  }
});

test("the tracker answers an issue search once per query with no event, and stands aside where it does not apply", async () => {
  const command = 'gh issue list --search "merge hangs"';
  await inSession(TRACKER, {}, async ({ dir, seen, log }) => {
    const search = ghIssueSearchInCommand(command);
    const first = await judgeTracker(shellCall(dir, command), search, ample());
    assert.equal(first.action, "deny");
    assert.match(first.text, /^loom-code-shunt: this GitHub search is answered by Loom's tracker record/);
    assert.deepEqual([first.events, first.scope], [[], { org: "o", namespace: "code-x" }]);
    const again = await judgeTracker(shellCall(dir, command), search, ample());
    assert.deepEqual([again.action, again.events], ["allow", []]);
    assert.equal(seen.filter((s) => s.url === "/v1/tracker.duplicate_check").length, 1);
    assert.equal(log(), "", "an issue search is no code read: nothing is logged");
  });
  // A record that gives no verdict lets the search run.
  await inSession({}, {}, async ({ dir }) => {
    const v = await judgeTracker(shellCall(dir, command), ghIssueSearchInCommand(command), ample());
    assert.deepEqual(v, { action: "allow", events: [] });
  });
  for (const env of [{ LOOM_TRACKER_SHUNT: "off" }, { LOOM_MODE: "code" }]) {
    await inSession(TRACKER, env, async ({ dir, seen }) => {
      assert.equal(await judgeTracker(shellCall(dir, command), ghIssueSearchInCommand(command), ample()), null);
      assert.deepEqual(seen, []);
    });
  }
});
