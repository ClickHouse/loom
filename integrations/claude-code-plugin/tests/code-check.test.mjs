// What `loom doctor --client` and the loom-status skill report of the code
// hook in a checkout (lib/code-check.mjs): real git repositories in a temp
// directory, a stub server for the repository lookup and code.changed_paths,
// and the repository entry the hooks would have cached.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { codeCheck, codeCheckLines } from "../lib/code-check.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import { tmpStatePath, writeJsonFile, writePrivateFile } from "../lib/tmp-state.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const CHECK = fileURLToPath(new URL("../bin/loom-code-check.mjs", import.meta.url));
const TOKEN = `a.${Buffer.from(JSON.stringify({ sub: "dev", creator: "lead", org: "o", jti: "j1" })).toString("base64url")}.c`;
// A commit no checkout here holds: one the server indexed after the clone.
const SERVER_ONLY = "0123456789abcdef0123456789abcdef01234567";

function git(dir, ...args) {
  return execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...args], {
    cwd: dir,
    stdio: ["ignore", "pipe", "ignore"],
  })
    .toString()
    .trim();
}

const temp = (t, prefix) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
};

/** A repository on `main` with a.py, b.py and c.py committed once and an
 *  origin remote; its dir and sha. */
function repository(t) {
  const dir = temp(t, "loom-check-");
  for (const name of ["a.py", "b.py", "c.py"]) fs.writeFileSync(path.join(dir, name), `${name}\n`);
  git(dir, "init", "-q", "-b", "main");
  git(dir, "remote", "add", "origin", "https://github.com/x/y.git");
  git(dir, "add", ".");
  git(dir, "commit", "-qm", "c1");
  return { dir, sha: git(dir, "rev-parse", "HEAD") };
}

/**
 * `fn({seen, tmp, url})` with a stub server answering `answers` (url → body),
 * the hook's settings reset but `env`, and each of `roots` (dir → entry fields,
 * or a whole entry with `indexed`) cached as the hooks' lookup of it.
 */
async function session(t, { roots = {}, answers = {}, env = {} }, fn) {
  const tmp = temp(t, "loom-check-tmp-");
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
    });
    req.on("end", () => {
      seen.push({ url: req.url, body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answers[req.url] || {}));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  for (const [root, entry] of Object.entries(roots)) {
    const indexed = { indexed: true, org: "o", namespace: "code-x", repo: "x/y", branch: "main", matchedVia: "origin" };
    seedCache(root, tmp, { ts: Date.now(), remoteName: "origin", prefixes: [], ...indexed, ...entry });
  }
  placeCache(tmp, url, TOKEN);
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  const vars = hostEnv({ ...settings, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN, ...env });
  try {
    return await withEnv(vars, () => fn({ seen, tmp, url }));
  } finally {
    server.close();
  }
}

const lines = (r) => Object.fromEntries(codeCheckLines(r).map((l) => [l.name, [l.grade, l.detail]]));

test("local mode: the checkout holds the indexed commit, and its changed files run locally", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "checkout", "-q", "-b", "feature");
  fs.writeFileSync(path.join(dir, "a.py"), "mine\n");
  git(dir, "commit", "-qam", "mine");
  git(dir, "mv", "b.py", "bb.py");
  fs.writeFileSync(path.join(dir, "new.py"), "new\n");
  fs.writeFileSync(path.join(dir, ".gitignore"), "build/\n");
  fs.mkdirSync(path.join(dir, "build"));
  fs.writeFileSync(path.join(dir, "build", "out.py"), "ignored\n");
  await session(t, { roots: { [dir]: { asOf: sha } } }, async ({ seen }) => {
    const r = await codeCheck({ cwd: path.join(dir) });
    assert.deepEqual(r.checkout, { root: dir });
    assert.deepEqual(r.repository, {
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      branch: "main",
      matchedVia: "origin",
      defaultBranch: "",
    });
    assert.equal(r.indexedCommit, sha);
    assert.deepEqual(r.base, { mode: "local", commit: sha, ref: "", reason: "" });
    // The commit, both names of the rename and the untracked files; never the ignored one.
    assert.deepEqual(r.localFiles, { count: 5, sample: [".gitignore", "a.py", "b.py", "bb.py", "new.py"] });
    assert.deepEqual(r.principal, { subject: "dev", delegatedBy: "lead", source: "env" });
    assert.deepEqual(seen, [], "the cached entry and git answer it all");
    const l = lines(r);
    assert.equal(l.checkout[0], "PASS");
    assert.match(l.checkout[1], /x\/y branch main in o\/code-x, matched through the origin remote; indexed at /);
    assert.deepEqual(l.base, [
      "PASS",
      `local: this checkout holds the indexed commit ${sha.slice(0, 12)}; a file changed since it runs locally`,
    ]);
    assert.deepEqual(l["local-files"], [
      "PASS",
      "5 file(s) differ from the indexed commit and run locally: .gitignore, a.py, b.py, bb.py, new.py",
    ]);
    assert.deepEqual(l.principal, [
      "PASS",
      "the hook asks and records as dev, by the grants of lead (token from LOOM_API_KEY)",
    ]);
  });
});

test("server mode: behind the index, the server lists what changed from the merge base", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "update-ref", "refs/remotes/origin/main", sha);
  fs.writeFileSync(path.join(dir, "c.py"), "edited\n");
  const answers = { "/v1/code.changed_paths": { known: true, paths: ["b.py"], reason: "" } };
  await session(t, { roots: { [dir]: { asOf: SERVER_ONLY } }, answers }, async ({ seen }) => {
    const r = await codeCheck({ cwd: dir });
    assert.deepEqual(r.base, { mode: "server", commit: sha, ref: "refs/remotes/origin/main", reason: "" });
    assert.deepEqual(r.localFiles, { count: 2, sample: ["b.py", "c.py"] });
    assert.deepEqual(
      seen.map((s) => [s.url, s.body.base_commit, s.body.as_of]),
      [["/v1/code.changed_paths", sha, SERVER_ONLY]],
    );
    const l = lines(r);
    assert.equal(l.base[0], "PASS");
    assert.match(l.base[1], /^server: base [0-9a-f]{12}, the merge base with origin\/main; the server lists the files/);
    assert.match(l["local-files"][1], /^2 file\(s\) differ .*: b\.py, c\.py$/);
  });
});

test("unknown and capped modes warn that nothing is answered, with the push or pull fix", async (t) => {
  const { dir } = repository(t);
  for (const [reason, mode, code] of [
    ["base_unknown", "unknown", "index_base_unknown"],
    ["capped", "capped", "base_diff_capped"],
  ]) {
    const answers = { "/v1/code.changed_paths": { known: false, paths: [], reason } };
    await session(t, { roots: { [dir]: { asOf: SERVER_ONLY } }, answers }, async () => {
      const r = await codeCheck({ cwd: dir });
      assert.equal(r.base.mode, mode);
      assert.equal(r.base.reason, reason);
      assert.deepEqual(r.localFiles, { count: 0, sample: [] });
      const l = lines(r);
      assert.equal(l.base[0], "WARN");
      assert.match(l.base[1], new RegExp(`^${mode}: every read and search here runs locally \\(${code}\\): `));
      assert.match(l.base[1], /Fix: push or pull, then the index can answer\.$/);
      assert.equal(l["local-files"], undefined, "the base line says every file runs locally");
    });
  }
});

test("a lookup of its own leaves the repository cache the hooks share as they wrote it", async (t) => {
  const { dir, sha } = repository(t);
  const answers = {
    "/v1/code.repos": { repos: [{ org: "o", namespace: "code-y", repo: "x/y", branch: "main", readable: true }] },
    "/v1/code.index_status": { git_head: sha },
  };
  await session(t, { roots: { [dir]: { indexed: false, unresolved: true } }, answers }, async ({ seen, tmp, url }) => {
    const r = await codeCheck({ cwd: dir });
    assert.equal(r.repository.namespace, "code-y");
    assert.deepEqual(r.base, { mode: "local", commit: sha, ref: "", reason: "" });
    assert.deepEqual(seen.map((s) => [s.url, s.body.consumer]).slice(0, 2), [
      ["/v1/code.repos", "loom-code-check"],
      ["/v1/code.index_status", "loom-code-check"],
    ]);
    const cached = JSON.parse(fs.readFileSync(cachePathFor(dir, tmp, { serverUrl: url, token: TOKEN }), "utf8"));
    assert.equal(cached.unresolved, true);
  });
});

test("each off switch passes, named, where the base would warn", async (t) => {
  const { dir } = repository(t);
  const answers = { "/v1/code.changed_paths": { known: false, paths: [], reason: "base_unknown" } };
  const cases = [
    [{ LOOM_CODE_SHUNT: "off" }, "off by LOOM_CODE_SHUNT"],
    [{ LOOM_CODE_LOCAL_FIRST: "on" }, "off by local_first"],
    [{ LOOM_MODE: "memory" }, "off: this install runs in memory mode"],
  ];
  for (const [env, words] of cases) {
    await session(t, { roots: { [dir]: { asOf: SERVER_ONLY } }, answers, env }, async () => {
      const l = lines(await codeCheck({ cwd: dir }));
      assert.equal(l.base[0], "PASS", words);
      assert.ok(l.base[1].startsWith(`${words}; unknown: `), l.base[1]);
    });
  }
  git(dir, "config", "loom.codeShunt", "off");
  await session(t, { roots: { [dir]: { asOf: SERVER_ONLY } }, answers }, async () => {
    const r = await codeCheck({ cwd: dir });
    assert.deepEqual(r.off, { mode: false, env: false, localFirst: false, repository: true });
    const l = lines(r);
    assert.equal(l.base[0], "PASS");
    assert.ok(l.base[1].startsWith("off for this repository: git config loom.codeShunt; "), l.base[1]);
  });
});

test("a checkout with no index to answer from says why", async (t) => {
  const { dir } = repository(t);
  const bare = temp(t, "loom-check-bare-");
  git(bare, "init", "-q");
  const outside = temp(t, "loom-check-outside-");
  const refused = { repo: "x/y", namespace: "code-x", reason: "not_member" };
  const cases = [
    [{ roots: { [dir]: { indexed: false } } }, dir, "PASS", /not in this Loom's code index: every call runs$/],
    [
      { roots: { [dir]: { indexed: false, unreadable: refused } } },
      dir,
      "WARN",
      /code-x, which this token cannot read/,
    ],
    [{ roots: { [dir]: { indexed: false, unresolved: true } }, answers: {} }, dir, "WARN", /lookup got no answer/],
    [{}, bare, "PASS", /no git remote to match an index by/],
    [{ env: { LOOM_API_KEY: undefined } }, dir, "WARN", /no Loom token, so the hook looks nothing up/],
  ];
  for (const [opts, cwd, grade, words] of cases) {
    await session(t, opts, async () => {
      const r = await codeCheck({ cwd });
      assert.equal(r.repository, null);
      const l = lines(r);
      assert.equal(l.checkout[0], grade, String(words));
      assert.match(l.checkout[1], words);
      assert.equal(l.base, undefined);
    });
  }
  await session(t, {}, async () => {
    const l = lines(await codeCheck({ cwd: outside }));
    assert.deepEqual(l.checkout, ["PASS", "not inside a git checkout: the hook judges nothing here"]);
  });
});

test("reporting counts what waits to be posted, and warns when the server cannot take it", async (t) => {
  await session(t, {}, async ({ tmp, url }) => {
    const ts = Date.now() - 2 * 60 * 60 * 1000;
    const line = (n) => `${JSON.stringify({ v: 1, srv: url, ev: { event_id: `e${n}`, ts_ms: ts + n } })}\n`;
    writePrivateFile(path.join(tmp, "loom-code-events-0123456789ab.events.jsonl"), line(1) + line(2));
    writePrivateFile(path.join(tmp, "loom-code-events-retry-0123456789abcdef.jsonl"), line(3));
    let r = await codeCheck({ cwd: tmp });
    assert.equal(r.reporting.pendingEvents, 3);
    assert.ok(r.reporting.oldestPendingAge_s >= 7200);
    assert.deepEqual(lines(r).reporting[0], "WARN");
    assert.match(lines(r).reporting[1], /^3 event\(s\) wait to be posted, the oldest for 2 h/);
    writeJsonFile(tmpStatePath("code-events-n1", url, { tmp }), { ts: Date.now() });
    r = await codeCheck({ cwd: tmp });
    assert.equal(r.reporting.oldServer, true);
    assert.match(lines(r).reporting[1], /does not serve code\.hook_events yet.*Fix: upgrade the server\.$/);
  });
  await session(t, { env: { LOOM_SHUNT_REPORT: "off" } }, async () => {
    const l = lines(await codeCheck({ cwd: os.tmpdir() }));
    assert.deepEqual(l.reporting, [
      "PASS",
      "off by LOOM_SHUNT_REPORT: the hook records nothing; nothing waits to be posted",
    ]);
  });
});

test("loom-code-check.mjs --json prints parseable JSON and exits 0 without a token", (t) => {
  const { dir } = repository(t);
  const home = temp(t, "loom-check-home-");
  const run = spawnSync(process.execPath, [CHECK, "--json", "--cwd", dir], {
    env: hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: home }),
    encoding: "utf8",
    timeout: 10_000,
  });
  assert.equal(run.status, 0, run.stderr);
  const out = JSON.parse(run.stdout);
  assert.deepEqual(out.checkout, { root: dir });
  assert.equal(out.lookup.reason, "no_token");
  assert.deepEqual(
    out.checks.map((c) => [c.name, c.grade]),
    [
      ["checkout", "WARN"],
      ["reporting", "PASS"],
    ],
  );
  const text = spawnSync(process.execPath, [CHECK, "--cwd", dir], {
    env: hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: home }),
    encoding: "utf8",
  });
  assert.equal(text.status, 0);
  assert.match(text.stdout, /^\[WARN\] checkout: .*no Loom token/m);
});
