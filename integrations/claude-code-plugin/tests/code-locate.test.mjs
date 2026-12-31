import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { checkout, PLUGIN, stub } from "./code-hook-entry.mjs";
import { hostEnv } from "./host-env.mjs";
import { LISTED, runHook } from "./mode-session.mjs";

const chain = "Which files define the functions on the call chain from run_queue to choose_job?";
const dispatch = "Which files define the direct caller of choose_job, choose_job itself, and the handler it selects?";
const traceback =
  'A traceback says line 4 raised ValueError("bad width"). It came from either store_copy or run_queue. ' +
  "Which single file matches that physical line number, counting blank lines from the top of the file?";
const worker = "src/worker.py";
const jobs = "src/jobs.py";
const sink = "src/sink.py";
const guard = '    if width < 0:\n        raise ValueError("bad width")\n';
const files = {
  [worker]: "from .jobs import choose_job\ndef run_queue(width):\n" + guard + "    return choose_job(width)\n",
  [jobs]:
    'from .sink import store_copy\ndef choose_job(width):\n    table = {"save": store_copy}\n    return table["save"](width)\n',
  [sink]: "def store_copy(width):\n" + guard + "    return width\n",
};
const edit = "/v1/code.edit_context";
const callers = "/v1/code.callers";
const status = "/v1/code.index_status";
const repos = "/v1/code.repos";
const token = "private-fixture-token";
const exits = { found: 0, unavailable: 1, usage: 2, refused: 3, unresolved: 4 };

async function fixture(t, source = files) {
  const { dir } = checkout();
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-locate-")));
  t.after(() => {
    for (const folder of [dir, home]) fs.rmSync(folder, { recursive: true, force: true });
  });
  const git = (...args) =>
    execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@t", ...args], { cwd: dir, encoding: "utf8" }).trim();
  git("remote", "add", "origin", "https://" + LISTED.repo_key + ".git");
  for (const [file, text] of Object.entries(source)) fs.writeFileSync(path.join(dir, file), text);
  git("add", "src");
  git("commit", "-qm", "locations");
  const head = git("rev-parse", "HEAD");
  const replies = {
    [repos]: { repos: [{ ...LISTED, git_head: head }] },
    [status]: { ...LISTED, git_head: head, path_prefixes: ["src/"], fetch_overdue: false },
  };
  const statuses = {};
  const server = await stub(replies, statuses);
  t.after(server.close);
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: home,
    TMPDIR: home,
    LOOM_BASE_URL: server.url,
    LOOM_API_KEY: token,
    LOOM_MODE: "code",
  });
  async function run(input, expected, { args = ["--stdin"], vars } = {}) {
    const command = { args: [path.join(PLUGIN, "bin", "loom-code-locate.mjs"), ...args] };
    const { code, stdout, stderr } = await runHook(command, PLUGIN, { ...env, ...vars }, dir, input);
    const answer = typeof expected === "string" ? { status: expected } : { status: "found", commit: head, ...expected };
    assert.equal(stderr, "");
    assert.equal(code, exits[answer.status], stdout);
    assert.deepEqual(JSON.parse(stdout), answer);
    const seen = server.seen.splice(0);
    if (code === 0) {
      const lookup = answer.kind === "keyed_dispatch" ? callers : edit;
      assert.deepEqual(
        seen.map((s) => s.url),
        [repos, status, lookup],
      );
    }
    for (const { headers, body } of seen) {
      assert.equal(headers.authorization, "Bearer " + token);
      assert.doesNotMatch(
        JSON.stringify(body),
        /private-fixture|query|prompt|which files|traceback|bad width|ValueError|line 4|return /iu,
      );
    }
    return seen;
  }
  return { dir, head, replies, statuses, run };
}

function flow(head) {
  const symbols = [
    { id: "a", path: worker, name: "src.worker::run_queue", start_line: 2, end_line: 5 },
    { id: "b", path: jobs, name: "src.jobs::choose_job", start_line: 2, end_line: 4 },
  ].map((s) => ({ ...s, indexed_commit: head, source: "untrusted source" }));
  const hops = [{ caller: "a", callee: "b", path: worker, line: 5, tier: "treesitter", confidence: 0.8 }];
  return { flow: { status: "found", head, epistemic: "lower_bound", symbols, hops } };
}

function numbered(name, file, start) {
  const lines = files[file]
    .trimEnd()
    .split("\n")
    .slice(start - 1);
  return {
    unit_id: name,
    symbol: file.slice(0, -3).replace("/", ".") + "::" + name,
    kind: "symbol",
    tier: "treesitter",
    path: file,
    start_line: start,
    end_line: start + lines.length - 1,
    body: lines.map((line, i) => start + i + "\t" + line + "\n").join(""),
    elided: false,
  };
}

test("locate separates definition lines from calls and verifies both traceback candidates locally", async (t) => {
  const { head, replies, run } = await fixture(t);
  replies[edit] = flow(head);
  const seen = await run(chain + "\r\n", {
    kind: "static_call_path",
    epistemic: "lower_bound",
    locations: [
      { role: "definition", name: "run_queue", path: worker, line: 2, calls_at: 5 },
      { role: "definition", name: "choose_job", path: jobs, line: 2 },
    ],
  });
  const { name, flow_to, source_mode } = seen.at(-1).body;
  assert.deepEqual([name, flow_to, source_mode], ["run_queue", "choose_job", "local_read"]);
  const definitions = [numbered("store_copy", sink, 1), numbered("run_queue", worker, 2)];
  replies[edit] = {
    definitions,
    edit_targets: definitions.map(({ unit_id }, i) => ({ name: unit_id, status: "resolved", definition_indices: [i] })),
  };
  const trace = await run(traceback, {
    kind: "traceback",
    epistemic: "numbered_source",
    locations: [{ role: "exception", name: "run_queue", path: worker, line: 4 }],
  });
  const request = trace.at(-1).body;
  assert.deepEqual(request.names, ["store_copy", "run_queue"]);
  assert.equal(request.source_mode, "numbered");
  replies[status].path_prefixes = [worker];
  await run(traceback, "unresolved");
  replies[status].path_prefixes = [];
  definitions[0].body = definitions[0].body.replace("return width", "return 0");
  await run(traceback, "unresolved");
});

test("locate returns a static dispatch candidate without copying the key or snippet", async (t) => {
  const { head, replies, run } = await fixture(t);
  const owner = "b".repeat(32);
  const target = "src.jobs::choose_job";
  const candidate = { path: sink, line: 1, import_line: 1, head };
  replies[callers] = {
    seed_symbols: [target],
    ambiguous: false,
    truncated: false,
    candidates: [],
    dispatch_seeds: [],
    ambiguous_calls: 0,
    unresolved_calls: 0,
    epistemic: "exact",
    causes: [],
    by_hop_counts: { 1: 1 },
    edges: [
      {
        edge_kind: "calls",
        path: worker,
        line: 5,
        tier: "treesitter",
        confidence: 1,
        from_symbol: "src.worker::run_queue",
        to_symbol: target,
        from_symbol_id: "a".repeat(32),
        to_symbol_id: owner,
      },
    ],
    boundaries: [
      {
        owner,
        path: jobs,
        line: 4,
        form: "keyed_dispatch",
        key: "save",
        snippet: "untrusted",
        selection: { name: "store_copy", line: 3, candidate },
      },
    ],
  };
  const seen = await run(dispatch, {
    kind: "keyed_dispatch",
    epistemic: "lower_bound",
    locations: [
      { role: "immediate_caller", path: worker, name: "run_queue", call_line: 5 },
      { role: "dispatcher", path: jobs, name: "choose_job", dispatch_line: 4, selection_line: 3, import_line: 1 },
      { role: "selected_handler", path: sink, name: "store_copy", definition_line: 1 },
    ],
  });
  assert.equal(seen.at(-1).body.name, "choose_job");
  const current = replies[callers].epistemic;
  replies[callers].epistemic = "partial";
  await run(dispatch, "unresolved");
  replies[callers].epistemic = current;
  candidate.head = "c".repeat(40);
  await run(dispatch, "unresolved");
});

test("locate requires current status and a clean indexed checkout", async (t) => {
  const { head, replies, run, dir } = await fixture(t);
  const fresh = replies[status];
  const old = "d".repeat(40);
  replies[edit] = flow(head);
  replies[repos].repos[0].readable = false;
  assert.ok((await run(chain, "refused")).every((s) => s.url === repos));
  replies[repos].repos[0].readable = true;
  for (const info of [{}, { ...fresh, fetch_overdue: true }, { ...fresh, git_head: old }]) {
    replies[status] = info;
    assert.ok(!(await run(chain, "unresolved")).some((s) => s.url === edit));
  }
  replies[status] = fresh;
  replies[edit] = flow(old);
  await run(chain, "unresolved");
  replies[edit] = "server error with private-fixture-token";
  await run(chain, "unavailable");
  const untracked = "src/shadow.py";
  fs.writeFileSync(path.join(dir, untracked), files[jobs]);
  replies[edit] = flow(head);
  Object.assign(replies[edit].flow.symbols[1], { path: untracked, name: "src.shadow::choose_job" });
  assert.equal((await run(chain, "unresolved")).at(-1).url, edit);
  replies[edit] = flow(head);
  fs.appendFileSync(path.join(dir, sink), "# local change\n");
  assert.ok(!(await run(chain, "unresolved")).some((s) => s.url === edit));
});

test("locate rejects unsafe input and unsupported questions before any request", async (t) => {
  const { run } = await fixture(t);
  for (const args of [[], ["--stdin", "extra"], [chain]]) assert.deepEqual(await run(chain, "usage", { args }), []);
  for (const input of ["", chain + "\n" + traceback, Buffer.from([0xff]), "é".repeat(2049)])
    assert.deepEqual(await run(input, "usage"), []);
  for (const vars of [{ LOOM_MODE: "memory" }, { LOOM_API_KEY: "" }])
    assert.deepEqual(await run(chain, "refused", { vars }), []);
  assert.deepEqual(await run("Who calls choose_job?", "unresolved"), []);
});

test("locate declines an older negative whose matching prefix omits another raise", async (t) => {
  const extra =
    'def store_copy(width):\n    size = width\n    adjusted = size + 1\n    raise ValueError("bad width")\n';
  const { replies, run } = await fixture(t, { ...files, [sink]: extra });
  const older = {
    ...numbered("store_copy", sink, 1),
    end_line: 3,
    body: "1\tdef store_copy(width):\n2\t    size = width\n3\t    adjusted = size + 1\n",
  };
  const definitions = [older, numbered("run_queue", worker, 2)];
  replies[edit] = {
    definitions,
    edit_targets: definitions.map(({ unit_id }, i) => ({ name: unit_id, status: "resolved", definition_indices: [i] })),
  };
  await run(traceback, "unresolved");
});

test("locate distinguishes a status outage from a refusal", async (t) => {
  const { replies, statuses, run } = await fixture(t);
  replies[status] = { detail: { retryable: true } };
  for (const code of [503, 403]) {
    statuses[status] = code;
    assert.equal((await run(chain, "unavailable")).at(-1).url, status);
  }
  replies[status] = { detail: { retryable: false } };
  assert.equal((await run(chain, "refused")).at(-1).url, status);
});

test("locate leaves a missing dispatcher with the host", async (t) => {
  const { replies, statuses, run } = await fixture(t);
  statuses[callers] = 404;
  replies[callers] = { detail: { code: "RESOURCE_NOT_FOUND" } };
  await run(dispatch, "unresolved");
  replies[callers] = { detail: { code: "UNKNOWN_OP" } };
  await run(dispatch, "unavailable");
});

test("locate declines a numbered match inside a multiline string at HEAD", async (t) => {
  const draft = '"""\ndef run_queue(width):\n    size = width\n    raise ValueError("bad width")\n"""\n';
  const { replies, run } = await fixture(t, { ...files, [worker]: draft });
  const stale = {
    ...numbered("run_queue", worker, 2),
    end_line: 4,
    body: '2\tdef run_queue(width):\n3\t    size = width\n4\t    raise ValueError("bad width")\n',
  };
  const definitions = [numbered("store_copy", sink, 1), stale];
  replies[edit] = {
    definitions,
    edit_targets: definitions.map(({ unit_id }, i) => ({ name: unit_id, status: "resolved", definition_indices: [i] })),
  };
  await run(traceback, "unresolved");
});

test("locate never fetches a blob a partial clone lacks", async (t) => {
  const { dir, head, replies, run } = await fixture(t);
  const git = (cwd, ...args) => execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
  const upstream = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-locate-upstream-")));
  t.after(() => fs.rmSync(upstream, { recursive: true, force: true }));
  git(upstream, "clone", "-q", "--bare", dir, "full.git");
  const full = path.join(upstream, "full.git");
  for (const name of ["uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"]) git(full, "config", name, "true");
  git(dir, "remote", "add", "partial", pathToFileURL(full).href);
  git(dir, "config", "remote.partial.promisor", "true");
  git(dir, "config", "remote.partial.partialclonefilter", "blob:none");
  const blob = git(dir, "rev-parse", head + ":" + sink);
  const definitions = [numbered("store_copy", sink, 1), numbered("run_queue", worker, 2)];
  replies[edit] = {
    definitions,
    edit_targets: definitions.map(({ unit_id }, i) => ({ name: unit_id, status: "resolved", definition_indices: [i] })),
  };
  await run(traceback, {
    kind: "traceback",
    epistemic: "numbered_source",
    locations: [{ role: "exception", name: "run_queue", path: worker, line: 4 }],
  });
  const object = path.join(dir, ".git", "objects", blob.slice(0, 2), blob.slice(2));
  fs.rmSync(object, { force: true });
  await run(traceback, "unresolved");
  // The clone can fetch it, so only the command's own refusal kept it out.
  const missing = () => git(dir, "rev-list", "--objects", "--missing=print", head).includes("?" + blob);
  assert.ok(missing());
  git(dir, "cat-file", "blob", blob);
  assert.ok(!missing());
});
