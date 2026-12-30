// A fork resolves to its upstream's index. The checkout's
// remotes become one ordered candidate list (origin, upstream, the rest; or
// the repository LOOM_CODE_REPO names, alone), every hook resolves through the one lookup in
// lib/repo-scope.mjs, and the primer says how the checkout matched.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, execSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  cachePathFor,
  candidateLookupOutcome,
  checkoutRemotes,
  checkoutRepoSlugs,
  indexStanding,
  LOOKUP_ENTRIES_MAX,
  LOOKUP_ENTRY_CHARS_MAX,
  lookupIndexedRepo,
  nameSlug,
  namesRemote,
  ownIndexed,
  ownRepository,
  remoteAt,
  repoLookupOutcome,
  resolveIndexedRepo,
  scopeKey,
} from "../lib/repo-scope.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { matchNoteLine, notIndexedLine } from "../lib/session-start.mjs";
import { repoIdentity, resolveRemote, resolveScope } from "../lib/loom-client.mjs";
import { teamRulesNamespace } from "../lib/file-context.mjs";

/** A temp checkout with `remotes` ([name, url] in add order) on `branch`. */
function checkout(remotes, branch = "master") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-repo-"));
  // No shell: cmd.exe and sh quote a remote in different ways.
  execFileSync("git", ["init", "-q", "-b", branch], { cwd: dir });
  for (const [name, url] of remotes) execFileSync("git", ["remote", "add", name, url], { cwd: dir });
  return fs.realpathSync(dir);
}

const NO_OVERRIDE = {};

test("candidates: origin, then upstream, then the rest in git remote order", () => {
  const dir = checkout([
    ["alpha", "https://github.com/alpha/tool"],
    ["upstream", "git@github.com:ClickHouse/ClickHouse.git"],
    ["origin", "git@github.com:someone/ClickHouse.git"],
    ["zeta", "https://github.com/zeta/other.git"],
  ]);
  assert.deepEqual(checkoutRepoSlugs(dir, NO_OVERRIDE), [
    "someone/clickhouse",
    "clickhouse/clickhouse",
    "alpha/tool",
    "zeta/other",
  ]);
  assert.deepEqual(
    checkoutRemotes(dir, NO_OVERRIDE).map((r) => r.via),
    ["origin", "upstream", "remote:alpha", "remote:zeta"],
  );
  // the display name keeps the remote's own spelling
  assert.equal(checkoutRemotes(dir, NO_OVERRIDE)[0].name, "someone/ClickHouse");
});

test("candidates: de-duplicated across URL forms", () => {
  const dir = checkout([
    ["origin", "git@github.com:ClickHouse/loom.git"],
    ["mirror", "https://github.com/clickhouse/loom"],
    ["upstream", "https://github.com/ClickHouse/loom.git"],
  ]);
  assert.deepEqual(checkoutRepoSlugs(dir, NO_OVERRIDE), ["clickhouse/loom"]);
});

test("candidates: the checkout's remotes first, LOOM_CODE_REPO after them; none outside a repository", () => {
  const dir = checkout([["origin", "git@github.com:someone/ClickHouse.git"]]);
  assert.deepEqual(checkoutRepoSlugs(dir, { LOOM_CODE_REPO: "ClickHouse/ClickHouse" }), [
    "someone/clickhouse",
    "clickhouse/clickhouse",
  ]);
  assert.deepEqual(checkoutRepoSlugs(dir, { LOOM_CODE_REPO: "https://github.com/o/n.git" }), [
    "someone/clickhouse",
    "o/n",
  ]);
  assert.deepEqual(checkoutRemotes(dir, { LOOM_CODE_REPO: "o/n" })[1].via, "configured");
  // a configured repository the checkout already names is not a second candidate
  assert.deepEqual(checkoutRepoSlugs(dir, { LOOM_CODE_REPO: "someone/ClickHouse" }), ["someone/clickhouse"]);
  // a bare name stays a bare name
  assert.deepEqual(checkoutRepoSlugs(dir, { LOOM_CODE_REPO: "loom" }), ["someone/clickhouse", "loom"]);
  const bare = fs.mkdtempSync(path.join(os.tmpdir(), "not-a-repo-"));
  assert.deepEqual(checkoutRepoSlugs(bare, NO_OVERRIDE), []);
});

/** A code.repos / index_status stand-in: `rows` answer code.repos. */
function server(rows) {
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op === "code.repos") return { repos: rows };
    return { path_prefixes: [], git_head: "abc", fast_tier_lag: 0 };
  };
  return { calls, post };
}

const CH = { repo: "ClickHouse/ClickHouse", org: "clickhouse", namespace: "code-clickhouse", branch: "master" };

test("a checkout whose origin is a fork and whose upstream is indexed resolves to upstream", async () => {
  const dir = checkout(
    [
      ["origin", "git@github.com:someone/ClickHouse.git"],
      ["upstream", "https://github.com/ClickHouse/ClickHouse"],
    ],
    "my-feature",
  );
  const { calls, post } = server([{ ...CH, matched_via: "candidate", checkout_slug: "clickhouse/clickhouse" }]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-cache-"));
  const entry = await resolveIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
  assert.equal(entry.indexed, true);
  assert.equal(entry.namespace, "code-clickhouse");
  assert.equal(entry.branch, "master", "a fork's feature branch reads the default-branch index");
  assert.equal(entry.matchedVia, "upstream");
  // one code.repos naming every candidate
  assert.deepEqual(calls[0][1].repos, ["github.com/someone/clickhouse", "github.com/clickhouse/clickhouse"]);
  assert.equal("repo" in calls[0][1], false);
  // the shared cache answers the next hook without a call
  const again = await resolveIndexedRepo(dir, {
    env: NO_OVERRIDE,
    token: "t",
    tmp,
    post: async () => {
      throw new Error("must not call");
    },
  });
  assert.equal(again.namespace, "code-clickhouse");
  assert.ok(fs.existsSync(cachePathFor(dir, tmp, { token: "t" })));
});

test("the branch pick: own branch, the server's default branch, the remote's HEAD, main, master, the first row", async () => {
  const dir = checkout([["upstream", "https://github.com/ClickHouse/ClickHouse"]], "my-feature");
  execSync("git -c user.email=t@t -c user.name=t commit -q --allow-empty -m c", { cwd: dir });
  const row = (branch, extra = {}) => ({ ...CH, namespace: `code-${branch}`, branch, ...extra });
  const pick = async (rows, branch = "my-feature") => {
    execSync(`git checkout -q -B ${branch}`, { cwd: dir });
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-cache-"));
    const entry = await resolveIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post: server(rows).post, tmp });
    fs.rmSync(tmp, { recursive: true, force: true });
    return entry;
  };
  const rows = ["main", "master", "develop", "release"].map((b) => row(b));
  assert.equal((await pick(rows, "release")).namespace, "code-release", "the checkout's own branch");
  const withDefault = rows.map((r) => ({ ...r, default_branch: "develop" }));
  const hit = await pick(withDefault);
  assert.deepEqual([hit.namespace, hit.defaultBranch, hit.remoteName], ["code-develop", "develop", "upstream"]);
  // No default from the server: the remote's HEAD names it.
  assert.equal((await pick(rows)).namespace, "code-main", "main before master");
  execSync("git update-ref refs/remotes/upstream/release HEAD", { cwd: dir });
  execSync("git symbolic-ref refs/remotes/upstream/HEAD refs/remotes/upstream/release", { cwd: dir });
  assert.equal((await pick(rows)).namespace, "code-release");
  assert.equal((await pick(withDefault)).namespace, "code-develop", "the server's default first");
  execSync("git symbolic-ref -d refs/remotes/upstream/HEAD", { cwd: dir });
  assert.equal((await pick(rows.filter((r) => r.branch !== "main"))).namespace, "code-master");
  assert.equal((await pick([row("develop"), row("release")])).namespace, "code-develop", "the first row");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("a fork with no upstream remote resolves through the server's fork_of row", async () => {
  const dir = checkout([["origin", "git@github.com:someone/ClickHouse.git"]], "fix-1");
  const { calls, post } = server([{ ...CH, matched_via: "fork_of", checkout_slug: "someone/clickhouse" }]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-cache-"));
  const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
  // the request names the remote's host: the server asks GitHub about no other candidate
  assert.deepEqual(calls[0][1].repos, ["github.com/someone/clickhouse"]);
  assert.equal(entry.namespace, "code-clickhouse");
  assert.equal(entry.matchedVia, "fork_of");
  assert.equal(entry.checkoutSlug, "someone/clickhouse");
  assert.equal(
    matchNoteLine(entry, remotes),
    "# Loom code index: someone/ClickHouse is a fork of ClickHouse/ClickHouse → code-clickhouse",
  );
});

test("the lookup names a remote on github.com with its host and any other by owner and name alone", () => {
  const onGitHub = [
    "https://github.com/someone/a0.git",
    "https://x-access-token:secret@github.com/someone/a1",
    "git@github.com:someone/a2.git",
    "github.com:someone/a3",
    "ssh://git@github.com:22/someone/a4.git",
    "https://GitHub.com/someone/a5",
    // the host aliases the server folds to github.com
    "ssh://git@ssh.github.com:443/someone/a6.git",
    "https://www.github.com/someone/a7",
    "git@ssh.github.com:someone/a8.git",
    // a trailing slash names the same repository
    "https://github.com/someone/a9.git/",
  ];
  // A `file` URL is a path on the machine, whatever its folders are named: it
  // is stated for no candidate.
  const onTheMachine = "file:///github.com/someone/b5";
  const elsewhere = [
    "git@git.internal.example:someone/b0.git",
    "https://gitlab.com/someone/b1",
    "https://github.com.internal.example/someone/b2",
    "https://github.com@git.internal.example/someone/b3",
    "https://github.com/group/someone/b4",
    onTheMachine,
    "github.com/someone/b6",
    "https://ssh.github.com.internal.example/someone/b7",
    "git@gist.github.com:someone/b8.git",
    "https://github.com/group/someone/b9/",
  ];
  const remotes = [...onGitHub, ...elsewhere].map((url, i) => [`r${i}`, url]);
  // One lookup names eight candidates: each checkout holds seven of the
  // remotes, and the configured repository is the eighth.
  const stated = [];
  let dir;
  for (let at = 0; at < remotes.length; at += 7) {
    dir = checkout(remotes.slice(at, at + 7));
    const candidates = checkoutRemotes(dir, { LOOM_CODE_REPO: "https://github.com/ClickHouse/ClickHouse.git" });
    assert.equal(candidates.at(-1).stated, "github.com/clickhouse/clickhouse");
    stated.push(...candidates.slice(0, -1).map((r) => r.stated));
  }
  // `git remote` lists by name, so the candidates are compared in sorted order
  assert.deepEqual(stated.sort(), [
    ...onGitHub.map((_, i) => `github.com/someone/a${i}`),
    ...elsewhere.flatMap((url, i) => (url === onTheMachine ? [] : [`someone/b${i}`])),
  ]);
  assert.equal(
    checkoutRemotes(dir, { LOOM_CODE_REPO: "ClickHouse/ClickHouse" }).at(-1).stated,
    "clickhouse/clickhouse",
  );
  // A user name that holds `@`: the host is the one after the last `@` of the authority.
  const loginWithAt = checkout([["origin", "https://ci@corp.example:made-up@github.com/someone/a10.git"]]);
  assert.deepEqual(
    checkoutRemotes(loginWithAt, NO_OVERRIDE).map((r) => r.stated),
    ["github.com/someone/a10"],
  );
});

test("origin matches first; unresolved and not-indexed stay distinct", () => {
  const remotes = [
    { slug: "clickhouse/loom", via: "origin", name: "ClickHouse/loom" },
    { slug: "clickhouse/clickhouse", via: "upstream", name: "ClickHouse/ClickHouse" },
  ];
  const loom = { repo: "ClickHouse/loom", org: "clickhouse", namespace: "code-loom", branch: "main" };
  const both = candidateLookupOutcome({ repos: [CH, loom] }, remotes);
  assert.equal(both.hit.namespace, "code-loom");
  assert.equal(both.via, "origin");
  // an unreadable origin row yields to the upstream
  const up = candidateLookupOutcome({ repos: [{ ...loom, readable: false }, CH] }, remotes);
  assert.equal(up.via, "upstream");
  assert.deepEqual(candidateLookupOutcome(null, remotes), { unresolved: true });
  assert.deepEqual(candidateLookupOutcome({ repos: [] }, remotes), { indexed: false });
});

test("primer lines: fork, upstream, origin, not indexed", () => {
  const remotes = [
    { slug: "someone/clickhouse", via: "origin", name: "someone/ClickHouse" },
    { slug: "clickhouse/clickhouse", via: "upstream", name: "ClickHouse/ClickHouse" },
  ];
  const entry = { indexed: true, repo: "ClickHouse/ClickHouse", namespace: "code-clickhouse" };
  assert.equal(
    matchNoteLine({ ...entry, matchedVia: "upstream", checkoutSlug: "clickhouse/clickhouse" }, remotes),
    "# Loom code index: matched the upstream remote ClickHouse/ClickHouse → code-clickhouse",
  );
  assert.equal(matchNoteLine({ ...entry, matchedVia: "origin" }, remotes), "");
  assert.equal(
    matchNoteLine({ ...entry, matchedVia: "configured" }, remotes),
    "# Loom code index: the configured code_repo ClickHouse/ClickHouse → code-clickhouse",
  );
  assert.equal(matchNoteLine({ indexed: false }, remotes), "");
  assert.equal(
    notIndexedLine(remotes),
    "# Loom code index: someone/ClickHouse (nor ClickHouse/ClickHouse) is not in this Loom's code index.\n\n",
  );
  assert.equal(
    notIndexedLine([remotes[0]], { indexed: false }),
    "# Loom code index: someone/ClickHouse is not in this Loom's code index.\n\n",
  );
});

// ---- the memory side: one repo:<id> tag for a fork and its upstream ----

function withoutRemoteOverride(fn) {
  const saved = process.env.LOOM_REPO_REMOTE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    return fn();
  } finally {
    if (saved !== undefined) process.env.LOOM_REPO_REMOTE = saved;
  }
}

test("repo identity: a fork origin with an upstream remote tags memories as the upstream", () => {
  withoutRemoteOverride(() => {
    const fork = checkout([
      ["origin", "git@github.com:someone/ClickHouse.git"],
      ["upstream", "https://github.com/ClickHouse/ClickHouse.git"],
    ]);
    const upstreamCheckout = checkout([["origin", "git@github.com:ClickHouse/ClickHouse.git"]]);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-id-"));
    const want = repoIdentity(resolveRemote(upstreamCheckout, { tmp })).id;
    // no cache yet: `upstream` is preferred over `origin`
    assert.equal(repoIdentity(resolveRemote(fork, { tmp })).id, want);
    assert.ok(resolveScope(fork).tags.includes(`repo:${want}`));
  });
});

test("repo identity: the shared cache's fork_of match names the upstream without a remote", () => {
  withoutRemoteOverride(() => {
    const fork = checkout([["origin", "git@github.com:someone/ClickHouse.git"]]);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-id-"));
    assert.equal(repoIdentity(resolveRemote(fork, { tmp })).slug, "someone/clickhouse");
    fs.writeFileSync(
      cachePathFor(fork, tmp),
      JSON.stringify({
        ts: Date.now(),
        indexed: true,
        org: "clickhouse",
        namespace: "code-clickhouse",
        repo: "ClickHouse/ClickHouse",
        matchedVia: "fork_of",
        checkoutSlug: "someone/clickhouse",
      }),
    );
    const id = repoIdentity(resolveRemote(fork, { tmp }));
    assert.equal(id.id, repoIdentity("git@github.com:ClickHouse/ClickHouse.git").id);
    // an origin match (no matchedVia) keeps the origin identity
    fs.writeFileSync(
      cachePathFor(fork, tmp),
      JSON.stringify({
        ts: Date.now(),
        indexed: true,
        org: "o",
        namespace: "n",
        repo: "someone/ClickHouse",
      }),
    );
    assert.equal(repoIdentity(resolveRemote(fork, { tmp })).slug, "someone/clickhouse");
  });
});

test("outside a git checkout, a named repository stands in for the remotes", async () => {
  assert.deepEqual(checkoutRemotes(null, NO_OVERRIDE), []);
  assert.equal(scopeKey(null, NO_OVERRIDE), null);
  const named = { LOOM_CODE_REPO: "ClickHouse/ClickHouse" };
  assert.deepEqual(checkoutRemotes(null, named), [
    {
      slug: "clickhouse/clickhouse",
      stated: "clickhouse/clickhouse",
      via: "configured",
      name: "ClickHouse/ClickHouse",
    },
  ]);
  assert.equal(scopeKey(null, named), "code-repo:clickhouse/clickhouse");
  assert.equal(scopeKey("/some/checkout", named), "/some/checkout");
  // The key is of the value as it is read, and a value with no repository identity has none.
  assert.equal(
    scopeKey(null, { LOOM_CODE_REPO: "https://ci:made-up@git.example/Acme/Api.git" }),
    "code-repo:https://git.example/acme/api.git",
  );
  for (const unnamed of [
    "acme/api@v2",
    "git.example/acme/api?name=made-up",
    "ci:made/up@git.example/acme/api",
    // a path on the machine, written with `\` or with `/`
    "C:\\Users\\ci\\acme\\api",
    "/srv/git/acme/api.git",
  ]) {
    assert.equal(scopeKey(null, { LOOM_CODE_REPO: unnamed }), null, unnamed);
    assert.equal(scopeKey("/some/checkout", { LOOM_CODE_REPO: unnamed }), "/some/checkout", unnamed);
  }
  // the plugin option works the same way
  assert.deepEqual(checkoutRepoSlugs(null, { CLAUDE_PLUGIN_OPTION_CODE_REPO: "o/n" }), ["o/n"]);
  const { calls, post } = server([{ ...CH, matched_via: "candidate", checkout_slug: "clickhouse/clickhouse" }]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-named-cache-"));
  const entry = await resolveIndexedRepo(null, { env: named, token: "t", post, tmp });
  assert.equal(entry.indexed, true);
  assert.equal(entry.namespace, "code-clickhouse");
  assert.equal(entry.matchedVia, "configured");
  assert.deepEqual(calls[0][1].repos, ["clickhouse/clickhouse"]);
  // the hooks and the MCP headers helper share the entry under the named key
  assert.equal(readCache(scopeKey(null, named), Date.now(), tmp, { token: "t" }).namespace, "code-clickhouse");
  // no checkout and nothing named: no lookup at all
  const none = server([]);
  assert.equal((await resolveIndexedRepo(null, { env: NO_OVERRIDE, token: "t", post: none.post, tmp })).indexed, false);
  assert.equal(none.calls.length, 0);
  // nor for a named value with no repository identity, a path on the machine
  // included: nothing is asked and no file is kept
  for (const value of ["git.example/acme/api?name=made-up", "C:\\Users\\ci\\acme\\api", "/srv/git/acme/api.git"]) {
    const kept = fs.mkdtempSync(path.join(os.tmpdir(), "loom-unnamed-cache-"));
    const asked = { env: { LOOM_CODE_REPO: value }, token: "t", post: none.post, tmp: kept };
    assert.equal((await resolveIndexedRepo(null, asked)).indexed, false, value);
    const looked = await lookupIndexedRepo(null, asked);
    assert.deepEqual([looked.remotes, looked.entry.indexed], [[], false], value);
    assert.equal(none.calls.length, 0, value);
    assert.deepEqual(fs.readdirSync(kept), [], value);
  }
});

test("a configured name of two parts with an `@` in its first and no `:` is not asked about by the parts after the `@`", async () => {
  // The key of `code.repos` reads such a name as a path whose owner holds the `@`
  // (the path rows of tests/unit/test_code_repos_key.py), so the two parts after the
  // `@` are the key of another repository: one the caller reads is not taken for it.
  const other = { org: "o", namespace: "code-other", branch: "main" };
  const rows = ["corp/api", "git.example/api"].map((repo) => ({ repo, ...other }));
  for (const value of ["acme@corp/api", "Acme@Corp/Api.git", "team@corp/api", "ci@git.example/api"]) {
    assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: value }), [], value);
    assert.equal(scopeKey(null, { LOOM_CODE_REPO: value }), null, value);
    assert.equal(scopeKey("/some/checkout", { LOOM_CODE_REPO: value }), "/some/checkout", value);
    const { calls, post } = server(rows);
    const kept = fs.mkdtempSync(path.join(os.tmpdir(), "loom-at-owner-cache-"));
    const asked = { env: { LOOM_CODE_REPO: value }, token: "t", post, tmp: kept };
    assert.equal((await resolveIndexedRepo(null, asked)).indexed, false, value);
    const looked = await lookupIndexedRepo(null, asked);
    assert.deepEqual([looked.remotes, looked.entry.indexed], [[], false], value);
    assert.equal(calls.length, 0, value);
    assert.deepEqual(fs.readdirSync(kept), [], value);
  }
  // With a `:` before its `/`, or with three parts, the key reads a login before the
  // `@` too: the name is asked about by its last two parts.
  assert.deepEqual(checkoutRepoSlugs(null, { LOOM_CODE_REPO: "helper::acme@corp/api" }), ["corp/api"]);
  assert.deepEqual(checkoutRepoSlugs(null, { LOOM_CODE_REPO: "ci@git.example/acme/api" }), ["acme/api"]);
});

test("inside an indexed checkout, the checkout's own index wins over LOOM_CODE_REPO", async () => {
  const dir = checkout([["origin", "https://github.com/ClickHouse/loom.git"]]);
  const LOOM = { repo: "ClickHouse/loom", org: "clickhouse", namespace: "code-loom", branch: "main" };
  const { post } = server([LOOM, CH]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-own-first-"));
  const entry = await resolveIndexedRepo(dir, {
    env: { LOOM_CODE_REPO: "ClickHouse/ClickHouse" },
    token: "t",
    post,
    tmp,
  });
  assert.equal(entry.namespace, "code-loom");
  assert.equal(entry.matchedVia, "origin");
});

test("a checkout with no index falls back to LOOM_CODE_REPO", async () => {
  const dir = checkout([["origin", "https://github.com/someone/unindexed.git"]]);
  const { post } = server([CH]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fallback-"));
  const entry = await resolveIndexedRepo(dir, {
    env: { LOOM_CODE_REPO: "ClickHouse/ClickHouse" },
    token: "t",
    post,
    tmp,
  });
  assert.equal(entry.namespace, "code-clickhouse");
  assert.equal(entry.matchedVia, "configured");
});

test("a bare LOOM_CODE_REPO name matches the one readable repository of that name", async () => {
  const LOOM = { repo: "ClickHouse/loom", org: "clickhouse", namespace: "code-loom", branch: "main" };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-bare-"));
  // outside a checkout: one full listing, matched on the name part
  const one = server([CH, LOOM]);
  const entry = await resolveIndexedRepo(null, { env: { LOOM_CODE_REPO: "loom" }, token: "t", post: one.post, tmp });
  assert.equal(entry.namespace, "code-loom");
  assert.deepEqual(one.calls[0][1].repos, []);
  // inside an unindexed checkout: the named lookup misses, then the listing matches
  const dir = checkout([["origin", "https://github.com/someone/unindexed.git"]]);
  // as the server does: a `repos` filter answers only the rows it names
  const two = { calls: [] };
  two.post = async (op, body) => {
    two.calls.push([op, body]);
    if (op !== "code.repos") return { path_prefixes: [], git_head: "abc" };
    const want = new Set(body.repos || []);
    return { repos: [CH, LOOM].filter((r) => !want.size || want.has(r.repo.toLowerCase())) };
  };
  const inCheckout = await resolveIndexedRepo(dir, {
    env: { LOOM_CODE_REPO: "Loom" },
    token: "t",
    post: two.post,
    tmp,
  });
  assert.equal(inCheckout.namespace, "code-loom");
  assert.deepEqual(
    two.calls.filter(([op]) => op === "code.repos").map(([, b]) => b.repos),
    [["github.com/someone/unindexed"], []],
  );
  // two owners with the name: neither is picked
  const fork = { ...LOOM, repo: "someone/loom", namespace: "code-loom-fork" };
  const amb = await resolveIndexedRepo(null, {
    env: { LOOM_CODE_REPO: "loom" },
    token: "t",
    post: server([LOOM, fork]).post,
    tmp: fs.mkdtempSync(path.join(os.tmpdir(), "loom-bare-amb-")),
  });
  assert.equal(amb.indexed, false);
});

test("a fork on another host with no upstream remote sends owner and name alone: no request names its host", async () => {
  for (const origin of [
    "git@git.internal.example:someone/ClickHouse.git",
    "https://token@git.internal.example:8443/someone/ClickHouse.git",
    "ssh://git@github.com.internal.example/someone/ClickHouse",
  ]) {
    const dir = checkout([["origin", origin]], "fix-1");
    const { calls, post } = server([]);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-cache-"));
    const { entry } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
    assert.equal(entry.indexed, false, origin);
    // What the server is told is all a lookup could pass on to a code host.
    assert.deepEqual(calls[0][1].repos, ["someone/clickhouse"], origin);
    assert.doesNotMatch(JSON.stringify(calls), /internal\.example|github\.com/, origin);
  }
});

// ---- whose index it is: the checkout's own repository, host included ----

test("an index's name is reduced as the server matches it: the last two segments", () => {
  assert.equal(nameSlug("ClickHouse/ClickHouse"), "clickhouse/clickhouse");
  assert.equal(nameSlug("git.example.com/Team/App"), "team/app");
  assert.equal(nameSlug("gitlab.com/group/sub/app"), "sub/app");
  assert.equal(nameSlug("https://git.example.com/team/app.git/"), "team/app");
  assert.equal(nameSlug("git@git.example.com:team/app.git"), "team/app");
  assert.equal(nameSlug("loom"), "");
  assert.equal(nameSlug(""), "");
});

test("a remote's host and path are one string for every form of its URL", () => {
  for (const url of [
    "git@git.example.com:Team/App.git",
    "https://git.example.com/team/app.git",
    "https://git.example.com/team/app/",
    "https://user@git.example.com/team/app",
    "ssh://git@git.example.com:7999/team/app.git",
    "ssh://git@GIT.EXAMPLE.COM/team/app",
    "git://git.example.com/team/app.git",
  ]) {
    assert.equal(remoteAt(url), "git.example.com/team/app", url);
  }
  // GitHub under each of its names, and a path of more than two segments.
  for (const url of [
    "git@github.com:Acme/App.git",
    "https://github.com/acme/app",
    "https://www.github.com/acme/app.git",
    "ssh://git@ssh.github.com:443/acme/app.git",
  ]) {
    assert.equal(remoteAt(url), "github.com/acme/app", url);
  }
  assert.equal(remoteAt("https://gitlab.com/group/sub/app.git"), "gitlab.com/group/sub/app");
  // The alias hosts the server folds are the host they serve.
  assert.equal(remoteAt("ssh://git@altssh.gitlab.com:443/group/app.git"), "gitlab.com/group/app");
  assert.equal(remoteAt("https://www.bitbucket.org/team/app"), "bitbucket.org/team/app");
  assert.equal(remoteAt("ssh://git@altssh.bitbucket.org:443/team/app.git"), "bitbucket.org/team/app");
  // The scp form with no user.
  assert.equal(remoteAt("github.com:Acme/App.git"), "github.com/acme/app");
  // A remote is read by the rule every other field of a candidate is read by:
  // without a user info of an `https` URL that holds a `/`.
  assert.equal(remoteAt("https://ci:made/up@git.example/acme/api.git"), "git.example/acme/api");
  // git reads a remote as written: one with a character that renders as
  // nothing, which the reader removes, names no host.
  for (const url of ["\u200bhttps://git.example/acme/api.git", "https://ci:made-up@git.example/acme/\u200bapi.git"]) {
    assert.equal(remoteAt(url), "", JSON.stringify(url));
  }
  // A Windows path is no remote with a host.
  for (const local of ["C:/repo/app", "C:\\repo\\app"]) assert.equal(remoteAt(local), "", local);
  // An alias of the SSH configuration is the host the URL spells: not the repository's.
  assert.equal(remoteAt("git@work:acme/app.git"), "work/acme/app");
  // A path that holds an `@` is the path of no host: the text before its `:` is no host.
  for (const url of ["ci:made-up@git.example/acme/api", "ci:made-up@git.example/api"]) {
    assert.equal(remoteAt(url), "", url);
  }
  // The login of `user@host:path` is no part of it.
  assert.equal(remoteAt("ci.bot@git.example:acme/api.git"), "git.example/acme/api");
  // With no scheme and no square bracket, a `:` before the last `@`: no host is read.
  assert.equal(remoteAt("ci:made-up@git.example:acme/api.git"), "");
  // The path is the one the server keys an index entry by: its dot segments
  // folded, and the digits after the `:` of `user@host:path` kept.
  assert.equal(remoteAt("https://git.example/acme/./api.git"), "git.example/acme/api");
  assert.equal(remoteAt("https://git.example/team/../acme/api.git"), "git.example/acme/api");
  assert.equal(remoteAt("git@git.example:5678/acme/api.git"), "git.example/5678/acme/api");
  // A local path, a file URL and a bare name are at no host.
  for (const url of ["/srv/git/app.git", "../app", "file:///srv/git/app.git", "app", "", undefined]) {
    assert.equal(remoteAt(url), "", String(url));
  }
});

test("an index names the remote's repository only on the same host", () => {
  // An index names a GitHub repository owner/name, and any other host's host/owner/name.
  assert.equal(namesRemote("Acme/App", "github.com/acme/app"), true);
  assert.equal(namesRemote("git.example.com/team/app", "git.example.com/team/app"), true);
  assert.equal(namesRemote("gitlab.com/group/sub/app", "gitlab.com/group/sub/app"), true);
  // The same owner and name on another host is another repository.
  assert.equal(namesRemote("acme/app", "git.example.com/acme/app"), false);
  assert.equal(namesRemote("git.example.com/acme/app", "github.com/acme/app"), false);
  assert.equal(namesRemote("git.example.com/acme/app", "git.example.org/acme/app"), false);
  assert.equal(namesRemote("gitlab.com/group/sub/app", "gitlab.com/other/sub/app"), false);
  // Nothing to compare: not the remote's.
  assert.equal(namesRemote("acme/app", ""), false);
  assert.equal(namesRemote("", "github.com/acme/app"), false);
});

const INTERNAL = { repo: "git.example.com/team/app", org: "o", namespace: "code-app", branch: "main" };

test("a host-qualified index matches its own host's remote in every form, and no other host's", () => {
  const candidate = (url) => [{ slug: "team/app", via: "origin", name: "team/app", at: remoteAt(url) }];
  for (const url of [
    "git@git.example.com:team/app.git",
    "https://git.example.com/team/app.git",
    "ssh://git@git.example.com:7999/team/app.git",
  ]) {
    const hit = candidateLookupOutcome({ repos: [INTERNAL] }, candidate(url), "main");
    assert.equal(hit.hit?.namespace, "code-app", url);
    assert.equal(hit.via, "origin", url);
  }
  // The server lists it for any `team/app`: one on GitHub, or on another host, is not it.
  for (const url of ["git@github.com:team/app.git", "https://git.example.org/team/app.git"]) {
    assert.deepEqual(candidateLookupOutcome({ repos: [INTERNAL] }, candidate(url), "main"), { indexed: false }, url);
  }
  // A candidate with no remote of its own (the configured repository) is matched on its name.
  const configured = [{ slug: "team/app", via: "configured", name: "team/app" }];
  assert.equal(candidateLookupOutcome({ repos: [INTERNAL] }, configured, "main").via, "configured");
  assert.equal(repoLookupOutcome({ repos: [INTERNAL] }, "team/app").hit.namespace, "code-app");
  // A repository a `gh` command names is GitHub's: the shunt's tracker search takes no other host's index for it.
  assert.deepEqual(repoLookupOutcome({ repos: [INTERNAL] }, "team/app", "", "github.com/team/app"), {
    indexed: false,
  });
  assert.equal(
    repoLookupOutcome({ repos: [CH] }, "clickhouse/clickhouse", "", "github.com/clickhouse/clickhouse").hit.namespace,
    "code-clickhouse",
  );
});

test("a checkout whose origin ends in a slash is matched to its index entry", async () => {
  // git keeps the address as written; a remote read as no repository leaves the checkout without a candidate.
  const lookup = async (url, rows) => {
    const dir = checkout([["origin", url]]);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-slash-"));
    const { calls, post } = server(rows);
    const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
    return { entry, remotes, sent: calls[0]?.[1].repos };
  };
  for (const url of ["https://github.com/ClickHouse/ClickHouse/", "https://github.com/ClickHouse/ClickHouse.git/"]) {
    const { entry, remotes, sent } = await lookup(url, [{ ...CH, repo_key: "github.com/clickhouse/clickhouse" }]);
    assert.deepEqual(
      remotes,
      [
        {
          slug: "clickhouse/clickhouse",
          stated: "github.com/clickhouse/clickhouse",
          via: "origin",
          // the display name keeps the remote's own spelling
          name: "ClickHouse/ClickHouse",
          at: "github.com/clickhouse/clickhouse",
        },
      ],
      url,
    );
    assert.deepEqual(sent, ["github.com/clickhouse/clickhouse"], url);
    assert.deepEqual(
      [entry.indexed, entry.namespace, entry.matchedVia, entry.own],
      [true, "code-clickhouse", "origin", true],
      url,
    );
  }
  // Another host's remote is still named to the server by owner and name alone,
  // and takes the index of its own host and no namesake's.
  const internal = await lookup("https://git.example.com/Team/App/", [INTERNAL]);
  assert.deepEqual(internal.sent, ["team/app"]);
  assert.equal(internal.remotes[0].name, "Team/App");
  assert.equal(internal.entry.namespace, "code-app");
  const elsewhere = await lookup("https://git.example.org/team/app/", [INTERNAL]);
  assert.equal(elsewhere.entry.indexed, false);
  assert.equal(notIndexedLine(elsewhere.remotes), "# Loom code index: team/app is not in this Loom's code index.\n\n");
  // An address of slashes alone is no candidate.
  const none = await lookup("file:///", [CH]);
  assert.deepEqual([none.remotes, none.sent, none.entry.indexed], [[], undefined, false]);
});

test("a checkout whose origin names a host in brackets is matched to its index entry in every form", async () => {
  // The entry `code.repo.add` stores for a URL on such a host, as `code.repos`
  // lists it: the host keeps its brackets in the name and in the key.
  const listed = {
    repo: "[2001:db8::1]/acme/api",
    org: "o",
    namespace: "code-api",
    branch: "main",
    source: "registry",
    repo_key: "[2001:db8::1]:8443/acme/api",
  };
  for (const url of [
    "git@[2001:db8::1]:acme/api.git",
    "[2001:db8::1]:acme/api.git",
    "git@[2001:DB8::1]:Acme/Api.git",
    "https://[2001:db8::1]:8443/acme/api.git",
    "ssh://git@[2001:db8::1]:2222/acme/api.git",
  ]) {
    // The host is the text in the brackets, whole: no `:` in it ends it.
    assert.equal(remoteAt(url), "[2001:db8::1]/acme/api", url);
    const dir = checkout([["origin", url]]);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-brackets-"));
    // A server that sends the entry's key, with a port after the brackets and
    // with none, and one that sends the name alone.
    for (const row of [listed, { ...listed, repo_key: "[2001:db8::1]/acme/api" }, { ...listed, repo_key: undefined }]) {
      const { calls, post } = server([row]);
      const { entry, remotes } = await lookupIndexedRepo(dir, {
        env: NO_OVERRIDE,
        token: "t",
        post,
        tmp,
        cache: false,
      });
      assert.deepEqual([remotes[0].slug, remotes[0].at], ["acme/api", "[2001:db8::1]/acme/api"], url);
      assert.deepEqual(calls[0]?.[1].repos, ["acme/api"], url);
      assert.deepEqual(
        [entry.indexed, entry.namespace, entry.matchedVia, entry.own],
        [true, "code-api", "origin", true],
        url,
      );
    }
    // A key that writes the host without its brackets is not the origin's
    // text: the entry is found by its name and is not taken as the checkout's
    // own.
    const { post } = server([{ ...listed, repo_key: "2001:db8::1:8443/acme/api" }]);
    const { entry } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp, cache: false });
    assert.deepEqual([entry.indexed, entry.namespace, entry.own], [true, "code-api", false], url);
  }
  // The same owner and name on another host in brackets is another repository.
  const elsewhere = [
    { slug: "acme/api", via: "origin", name: "acme/api", at: remoteAt("git@[2001:db8::2]:acme/api.git") },
  ];
  assert.deepEqual(candidateLookupOutcome({ repos: [listed] }, elsewhere, "main"), { indexed: false });
  // An address is read as the remote spells it, lower-cased, in a URL as after
  // a login: the entry's name and key hold that text, not a shorter form of it.
  const spelled = { ...listed, repo: "[2001:0db8::1]/acme/api", repo_key: "[2001:0db8::1]:8443/acme/api" };
  for (const url of [
    "https://[2001:0DB8::1]:8443/acme/api.git",
    "ssh://git@[2001:0db8::1]:2222/acme/api.git",
    "git@[2001:0DB8::1]:acme/api.git",
  ]) {
    assert.equal(remoteAt(url), "[2001:0db8::1]/acme/api", url);
    const own = [{ slug: "acme/api", via: "origin", name: "acme/api", at: remoteAt(url) }];
    for (const row of [spelled, { ...spelled, repo_key: undefined }]) {
      assert.equal(candidateLookupOutcome({ repos: [row] }, own, "main").hit, row, url);
      // One listed row is picked by its name: this compares its key, or with none its name, with the origin.
      assert.equal(ownRepository(row, remoteAt(url)), true, url);
    }
  }
  assert.equal(remoteAt("https://[2001:db8:0:0:0:0:0:1]/acme/api.git"), "[2001:db8:0:0:0:0:0:1]/acme/api");
  assert.equal(remoteAt("https://[::ffff:192.0.2.1]/acme/api.git"), "[::ffff:192.0.2.1]/acme/api");
  // Brackets in a URL hold an address: one that holds a name, with a port or
  // without, is no URL, so it names no host.
  assert.equal(remoteAt("https://[v1.made-up]/acme/api.git"), "");
  assert.equal(remoteAt("ssh://git@[v1.made-up:2222]/acme/api.git"), "");
  // After a login the brackets hold any text, as the remote spells it.
  assert.equal(remoteAt("git@[v1.made-up]:acme/api.git"), "[v1.made-up]/acme/api");
  // None of the three origins finds the entry: each names another host than
  // the entry's, the two URLs by their reduction.
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-brackets-"));
  for (const url of [
    "https://[v1.made-up]/acme/api.git",
    "ssh://git@[v1.made-up:2222]/acme/api.git",
    "git@[v1.made-up]:acme/api.git",
  ]) {
    const { post } = server([listed]);
    const dir = checkout([["origin", url]]);
    const { entry } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp, cache: false });
    assert.equal(entry.indexed, false, url);
  }
  // A `[` that no `]` closes right before the `:` opens no host in brackets
  // and stands outside one: the remote names no host.
  assert.equal(remoteAt("git@[2001:db8::1]x:acme/api.git"), "");
  assert.equal(remoteAt("git@[2001:db8::1:acme/api.git"), "");
  // Brackets that hold a `/` are the brackets of no host, and brackets that a
  // `:` and no path follow are the host of no remote.
  assert.equal(remoteAt("git@[2001:db8::1/team]:acme/api.git"), "");
  assert.equal(remoteAt("[2001:db8::1]:"), "");
});

test("a remote with a square bracket outside the brackets of its host names no host and is no candidate", async () => {
  // The entries a lookup lists for `acme/api`: on the address, and on each of
  // the two names.
  const entry = (repo, key) => ({
    repo,
    org: "o",
    namespace: "code-api",
    branch: "main",
    source: "registry",
    repo_key: key,
  });
  const rows = [
    entry("[2001:db8::1]/acme/api", "[2001:db8::1]/acme/api"),
    entry("git.example/acme/api", "git.example/acme/api"),
    entry("v1.made-up/acme/api", "v1.made-up:2222/acme/api"),
  ];
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-brackets-"));
  const lookup = async (url) => {
    const dir = checkout([["origin", url]]);
    const { calls, post } = server(rows);
    const { entry: found, remotes } = await lookupIndexedRepo(dir, {
      env: NO_OVERRIDE,
      token: "t",
      post,
      tmp,
      cache: false,
    });
    const asked = calls.filter(([op]) => op === "code.repos").length;
    return [remotes.map((r) => r.at), asked, found.indexed, Boolean(found.own)];
  };
  for (const url of [
    // In the user info of a URL, written or percent-encoded.
    "ssh://git@[git.example]@[2001:db8::1]/acme/api.git",
    "ssh://git%40%5Bgit.example%5D@[2001:db8::1]/acme/api.git",
    "ssh://ci@[v1.made-up]@[2001:db8::1]/acme/api.git",
    "ssh://]@[2001:db8::1/acme/api.git",
    "ssh://%5Bv1.made-up%5D@git.example/acme/api.git",
    "ssh://git%40%5Bv1.made-up%5D@git.example/acme/api.git",
    "ssh://[git.example]@v1.made-up:2222/acme/api.git",
    // In the path, of a URL and of `login@host:path`.
    "ssh://[2001:db8::1]/acme@[v1.made-up]/api.git",
    "ssh://git@git.example/acme@[v1.made-up]/api.git",
    "ssh://git.example/acme%40%5Bv1.made-up%5D/api.git",
    "git@git.example:acme@[v1.made-up]:api.git",
    "https://git.example/acme/api%5D.git",
    // In the path of an `https` URL whose user info holds one too, and in its
    // user info behind a remote-helper prefix, which names another transport.
    "https://ci[bot]:made-up@git.example/acme/[api].git",
    "x-proto::https://ci[bot]@git.example/acme/api.git",
    // In the user info of a URL whose scheme is in upper case: the exception
    // for the HTTP transport is for a scheme in lower case.
    "HTTPS://ci[bot]@git.example/acme/api.git",
    // Beside the host.
    "https://git.example[2001:db8::1]/acme/api.git",
    // Escaped inside the brackets of the host: git decodes the URL and ends
    // the host at the bracket.
    "ssh://git@[2001%5D:db8::1]/acme/api.git",
    // Brackets that hold a `/`: `remoteAt` and the server read no host from them.
    "ssh://[v1.made-up/x]/acme/api.git",
    "git@[v1.made-up/x]:acme/api.git",
    // With no scheme, brackets that a login follows or that hold one: git
    // reads the text in them as the host.
    "[v1.made-up]:git@git.example:acme/api.git",
    "[2001:db8::1]:git@git.example:acme/api.git",
    "[2001:db8::1]:2222:git@git.example:acme/api.git",
    "[git@git.example]:acme/api.git",
    // A value that starts with no scheme and holds `://` after the host or
    // later in the path: git refuses it as an unknown protocol.
    "[v1.made-up]:git@git.example://acme/api.git",
    "[git@git.example]://acme/api.git",
    "[2001:db8::1]:git@git.example:acme://api.git",
    "[git@git.example]:acme://api.git",
    "[2001:db8::1]://acme/api.git",
    "git@[2001:db8::1]://acme/api.git",
    "git@[2001:db8::1]:acme://api.git",
    // With no scheme, brackets that no `:` follows.
    "[2001:db8::1]/acme/api.git",
    // Brackets after a character the reader removes: git reads the value as
    // written, and so reads other brackets, or none, as the host.
    "git.example:acme@\u200b[2001:db8::1]:acme/api.git",
    "ssh://git@\u200b[2001:db8::1]/acme/api.git",
    "ssh://git.example:+2222/acme@\u200b[2001:db8::1]/acme/api.git",
    // With no scheme, brackets in a value whose end the reader strips.
    "git@[2001:db8::1]:acme/api.git\u001f",
  ]) {
    assert.equal(remoteAt(url), "", url);
    assert.deepEqual(await lookup(url), [[], 0, false, false], url);
  }
  // Remotes with no bracket outside the host, or with one in the user info of an
  // `http` or `https` URL, are read, and each finds its own entry.
  for (const [url, at] of [
    ["ssh://git@[2001:db8::1]/acme/api.git", "[2001:db8::1]/acme/api"],
    ["ssh://ci@corp@[2001:db8::1]/acme/api.git", "[2001:db8::1]/acme/api"],
    ["ci@corp@[2001:db8::1]:acme/api.git", "[2001:db8::1]/acme/api"],
    ["ssh://git%40corp@git.example/acme/api.git", "git.example/acme/api"],
    ["git@git.example:acme/api.git", "git.example/acme/api"],
    ["ssh://git@v1.made-up:2222/acme/api.git", "v1.made-up/acme/api"],
    // A remote-helper prefix stands before the scheme, and the brackets after it
    // are the host's.
    ["x-proto::https://[2001:db8::1]:8443/acme/api.git", "[2001:db8::1]/acme/api"],
    // git's HTTP transport takes the host after the user info: a bracket there,
    // written or percent-encoded, changes no host, named or in brackets.
    ["https://ci[bot]:made-up@git.example/acme/api.git", "git.example/acme/api"],
    ["https://ci%5Bbot%5D:made-up@git.example/acme/api.git", "git.example/acme/api"],
    ["http://ci[bot]@git.example/acme/api.git", "git.example/acme/api"],
    ["https://ci[bot]:made-up@[2001:db8::1]/acme/api.git", "[2001:db8::1]/acme/api"],
  ]) {
    assert.deepEqual(await lookup(url), [[at], 1, true, true], url);
  }
});

// A git remote and the host/owner/name a client names a checkout of it by, ""
// for none: the rows the server and the Python SDK read too.
const REMOTES = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/repo_reference_rows.json", import.meta.url), "utf8"),
).remotes;

test("a remote whose text before its host holds a `/` or a square bracket names no host and is no candidate", async () => {
  const unnamed = REMOTES.filter(([, named]) => named === "").map(([remote]) => remote);
  assert.ok(unnamed.length >= 17);
  const row = { repo: "git.example/acme/api", org: "o", namespace: "code-api", branch: "main" };
  const rows = [
    { ...row, repo_key: "git.example/acme/api" },
    { ...row, repo: "[2001:db8::1]/acme/api", repo_key: "[2001:db8::1]/acme/api" },
  ];
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-host-mark-"));
  const lookup = async (url) => {
    const dir = checkout([["origin", url]]);
    const { calls, post } = server(rows);
    const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp, cache: false });
    return [remotes.map((r) => r.at), calls.filter(([op]) => op === "code.repos").length, entry.indexed];
  };
  for (const url of unnamed) {
    assert.equal(remoteAt(url), "", url);
    assert.deepEqual(checkoutRemotes(checkout([["origin", url]]), NO_OVERRIDE), [], url);
    assert.deepEqual(await lookup(url), [[], 0, false], url);
  }
  // Every other row finds the entry of the host it names. `remoteAt` reads that
  // host but behind a remote-helper prefix and after a login that holds a `?`,
  // where the candidate takes it from the reduction.
  const reduced = /^helper::|\?/;
  const read = REMOTES.filter(([, named]) => named && !named.includes("[team]"));
  assert.equal(read.filter(([url]) => reduced.test(url)).length, 2);
  for (const [url, named] of read) {
    assert.equal(remoteAt(url), reduced.test(url) ? "" : named, url);
    assert.deepEqual(await lookup(url), [[named], 1, true], url);
  }
});

test("a remote git reads otherwise than the lookup would names no host and is no candidate", async () => {
  const rows = [
    { repo: "git.example/acme/api", org: "o", namespace: "code-api", branch: "main", repo_key: "git.example/acme/api" },
    { repo: "v1.made-up/acme/api", org: "o", namespace: "code-api", branch: "main", repo_key: "v1.made-up/acme/api" },
    { repo: "team/api", org: "o", namespace: "code-api", branch: "main", repo_key: "team/api" },
    {
      repo: "[2001:db8::1]/acme/api",
      org: "o",
      namespace: "code-api",
      branch: "main",
      repo_key: "[2001:db8::1]/acme/api",
    },
  ];
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-read-otherwise-"));
  const lookup = async (url) => {
    const dir = checkout([["origin", url]]);
    const { calls, post } = server(rows);
    const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp, cache: false });
    return [remotes.map((r) => r.at), calls.filter(([op]) => op === "code.repos").length, entry.indexed];
  };
  for (const url of [
    // A character the reader removes, in the scheme separator, before the scheme
    // and in the path.
    "ssh:\u200b//git.example/acme/api.git",
    "\u200bssh://git.example/acme/api.git",
    "\u001fssh://git.example/acme/api.git",
    "ssh://git.example/acme/\u200bapi.git",
    // No scheme at the start and a `://` later.
    "git@git.example://acme/api.git",
    "x-proto::git@git.example://acme/api.git",
    // A port with a sign and an `@` after it: the lookup reads no host from the
    // text after that `@`.
    "ssh://git.example:+2222/acme@v1.made-up/acme/api.git",
    "ssh://git.example:-0/acme@v1.made-up/acme/api.git",
    // With no scheme and no brackets, a `:` before the last `@` of the text
    // before the first `/`.
    "git.example:acme@team/api.git",
    "ci:made-up@git.example:acme/api.git",
    "ci:made-up@git.example/acme/api",
    "ci:2222@git.example:acme/api.git",
    "x-proto::ci:made-up@git.example:acme/api.git",
  ]) {
    assert.equal(remoteAt(url), "", JSON.stringify(url));
    assert.deepEqual(await lookup(url), [[], 0, false], JSON.stringify(url));
  }
  // A login with no `:`, a login with a `:` before a host in brackets, a port
  // with no sign and a URL with no login are read.
  for (const [url, at] of [
    ["ci.bot@git.example:acme/api.git", "git.example/acme/api"],
    ["ci:made-up@[2001:db8::1]:acme/api.git", "[2001:db8::1]/acme/api"],
    ["git@git.example:acme/api.git", "git.example/acme/api"],
    ["ssh://git@git.example:2222/acme/api.git", "git.example/acme/api"],
    ["https://git.example/acme/api.git", "git.example/acme/api"],
  ]) {
    assert.equal(remoteAt(url), at, url);
    assert.deepEqual(await lookup(url), [[at], 1, true], url);
  }
});

/** The parts of a URL's user info that `value`, as JSON, holds. */
function userInfoIn(value) {
  const text = JSON.stringify(value);
  return ["ci:", "ci@", "made-up", "git@"].filter((mark) => text.includes(mark));
}

test("a checkout whose origin holds user info before a path of one part is matched to its index entry by host and name", async () => {
  // The server lists a repository of one part on a host other than github.com as host/name.
  const listed = {
    repo: "git.example/api",
    org: "o",
    namespace: "code-api",
    branch: "main",
    repo_key: "git.example/api",
  };
  const candidate = { slug: "git.example/api", stated: "git.example/api", via: "origin", at: "git.example/api" };
  const ask = async (dir, rows) => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-user-info-"));
    const { calls, post } = server(rows);
    const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
    const cached = entry.indexed ? fs.readFileSync(cachePathFor(dir, tmp, { token: "t" }), "utf8") : "";
    return { entry, remotes, calls, cached };
  };
  for (const [url, name] of [
    ["https://ci:made-up@git.example/api.git", "git.example/api"],
    ["https://made-up@git.example/api.git", "git.example/api"],
    ["https://ci@corp.example:made-up@git.example/api.git", "git.example/api"],
    // the host of a remote-helper address is the one its reduction names
    ["helper::https://ci:made-up@git.example/api", "git.example/api"],
    // the display name keeps the remote's own spelling
    ["HTTPS://ci:made-up@Git.Example/Api.git", "Git.Example/Api"],
    ["ssh://git@git.example/api.git", "git.example/api"],
  ]) {
    const dir = checkout([["origin", url]]);
    const hit = await ask(dir, [listed]);
    assert.deepEqual(hit.remotes, [{ ...candidate, name }], url);
    assert.deepEqual(hit.calls[0], ["code.repos", { consumer: "claude-code-shunt", repos: ["git.example/api"] }], url);
    assert.deepEqual(
      [hit.entry.indexed, hit.entry.namespace, hit.entry.matchedVia, hit.entry.checkoutSlug, hit.entry.own],
      [true, "code-api", "origin", "git.example/api", true],
      url,
    );
    // Where the server lists no entry, the session's first lines name the repository the same way.
    const miss = await ask(dir, []);
    const line = notIndexedLine(miss.remotes, miss.entry);
    assert.equal(line, `# Loom code index: ${name} is not in this Loom's code index.\n\n`, url);
    assert.deepEqual(
      userInfoIn([hit.calls, hit.remotes, hit.entry, hit.cached, miss.calls, miss.entry, line]),
      [],
      url,
    );
  }
});

test("an origin whose host the reduction alone names takes the index of that host and no namesake's", async () => {
  // The index of the origin's own host and path, and the same owner and name on
  // another host, listed first and on the branch the pick prefers.
  const own = {
    repo: "git.example/acme/api",
    org: "o",
    namespace: "code-api",
    branch: "main",
    repo_key: "git.example/acme/api",
  };
  const namesake = { ...own, repo: "corp/acme/api", namespace: "code-namesake", repo_key: "corp/acme/api" };
  const ask = async (dir, rows) => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-reduced-host-"));
    const { calls, post } = server(rows);
    const { entry, remotes } = await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token: "t", post, tmp });
    return { entry, remotes, calls };
  };
  for (const url of [
    // a login that holds an `@`
    "ci@corp@git.example:acme/api.git",
    // a remote-helper prefix
    "helper::https://git.example/acme/api.git",
    // `login@host/owner/name` with no `:`
    "ci@git.example/acme/api",
    // `host/owner/name` written with no scheme
    "git.example/acme/api",
  ]) {
    assert.equal(remoteAt(url), "", url);
    const dir = checkout([["origin", url]]);
    const candidate = {
      slug: "acme/api",
      stated: "acme/api",
      via: "origin",
      name: "acme/api",
      at: "git.example/acme/api",
    };
    const both = await ask(dir, [namesake, own]);
    assert.deepEqual(
      [both.entry.indexed, both.entry.namespace, both.entry.matchedVia, both.entry.own],
      [true, "code-api", "origin", true],
      url,
    );
    assert.deepEqual(both.remotes, [candidate], url);
    assert.deepEqual(both.calls[0], ["code.repos", { consumer: "claude-code-shunt", repos: ["acme/api"] }], url);
    // The row of the other host alone is not taken, readable or not.
    const other = await ask(dir, [namesake]);
    assert.deepEqual(other.entry.indexed, false, url);
    const refused = await ask(dir, [{ ...namesake, readable: false, unreadable_reason: "not_member" }]);
    assert.deepEqual([refused.entry.indexed, "unreadable" in refused.entry], [false, false], url);
    assert.deepEqual(userInfoIn([both, other, refused]), [], url);
  }
  // An owner and a name written alone name no host: the candidate has none, it
  // is matched on its name, and no row is the origin's own.
  const plain = await ask(checkout([["origin", "acme/api"]]), [own]);
  assert.deepEqual(plain.remotes, [{ slug: "acme/api", stated: "acme/api", via: "origin", name: "acme/api", at: "" }]);
  assert.deepEqual([plain.entry.namespace, plain.entry.own], ["code-api", false]);
});

test("the configured repository is read without the user info of its URL", () => {
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "https://ci:made-up@git.example/api.git" }), [
    { slug: "git.example/api", stated: "git.example/api", via: "configured", name: "git.example/api" },
  ]);
  // A value with no owner and name is the bare name it reduces to, in its own letter case.
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "https://ci:made-up@Api" }), [
    { slug: "api", stated: "api", via: "configured", name: "Api" },
  ]);
  // A name of two parts with an `@` in its first and no `:` is no candidate.
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "acme@corp/api" }), []);
  // A login before the host is no part of the candidate.
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "ci:made-up@Git.Example:Api.git" }), [
    { slug: "git.example/api", stated: "git.example/api", via: "configured", name: "git.example/api" },
  ]);
});

test("where an index of the remote's own host and its namesake without a host are both listed, the own one is picked", () => {
  // The namesake is on the base branch the pick prefers, and listed first.
  const namesake = { repo: "team/app", org: "o", namespace: "code-namesake", branch: "master" };
  const rows = { repos: [namesake, INTERNAL] };
  const origin = [{ slug: "team/app", via: "origin", name: "team/app", at: "git.example.com/team/app" }];
  for (const branch of ["feature-x", "master", "main", ""]) {
    assert.equal(candidateLookupOutcome(rows, origin, branch).hit.namespace, "code-app", branch);
  }
  // A checkout of the GitHub repository takes the entry without a host; the other host's is not its own.
  const github = [{ slug: "team/app", via: "origin", name: "team/app", at: "github.com/team/app" }];
  assert.equal(candidateLookupOutcome(rows, github, "main").hit.namespace, "code-namesake");
  // The own repository's branches are still picked among.
  const branches = { repos: [namesake, INTERNAL, { ...INTERNAL, namespace: "code-app-rel", branch: "rel" }] };
  assert.equal(candidateLookupOutcome(branches, origin, "rel").hit.namespace, "code-app-rel");
});

test("a GitHub remote matches its owner/name index", () => {
  const rows = { repos: [CH] };
  for (const url of ["git@github.com:ClickHouse/ClickHouse.git", "https://github.com/clickhouse/clickhouse"]) {
    const origin = [{ slug: "clickhouse/clickhouse", via: "origin", name: "ClickHouse/ClickHouse", at: remoteAt(url) }];
    assert.equal(candidateLookupOutcome(rows, origin, "master").hit.namespace, "code-clickhouse", url);
  }
  assert.equal(repoLookupOutcome(rows, "clickhouse/clickhouse").hit.namespace, "code-clickhouse");
  assert.deepEqual(repoLookupOutcome(rows, "clickhouse/other"), { indexed: false });
});

const UNKEYED_CH = CH;
const UNKEYED_INTERNAL = INTERNAL;

test("only a hit on the origin remote's own repository is the checkout's own index", async () => {
  const lookup = async (remotes, rows, env = NO_OVERRIDE) => {
    const dir = checkout(remotes);
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-own-"));
    return (await lookupIndexedRepo(dir, { env, token: "t", post: server(rows).post, tmp })).entry;
  };
  // The server says which host each entry's repository is on.
  const CH = { ...UNKEYED_CH, repo_key: "github.com/clickhouse/clickhouse" };
  const INTERNAL = { ...UNKEYED_INTERNAL, repo_key: "git.example.com/team/app" };
  const own = await lookup([["origin", "git@github.com:ClickHouse/ClickHouse.git"]], [CH]);
  assert.deepEqual([own.matchedVia, own.own, ownIndexed(own)], ["origin", true, true]);
  const internal = await lookup([["origin", "ssh://git@git.example.com:7999/team/app.git"]], [INTERNAL]);
  assert.deepEqual([internal.matchedVia, internal.own, ownIndexed(internal)], ["origin", true, true]);
  // An entry the operator named `owner/name` whose remote is on an internal host: the
  // checkout of that host is its own, and the GitHub repository of that name is not.
  const operators = { ...UNKEYED_CH, repo_key: "git.example.com/clickhouse/clickhouse", source: "config" };
  const onHost = await lookup([["origin", "https://git.example.com/ClickHouse/ClickHouse.git"]], [operators]);
  assert.deepEqual([onHost.matchedVia, onHost.own], ["origin", true]);
  const namesake = await lookup([["origin", "git@github.com:ClickHouse/ClickHouse.git"]], [operators]);
  assert.deepEqual([namesake.indexed, namesake.matchedVia, namesake.own], [true, "origin", false]);
  // A server that sends no key: an entry added by its remote is named by rule, and an
  // operator's entry, named freely, is not taken for the checkout's own.
  const added = await lookup(
    [["origin", "git@github.com:ClickHouse/ClickHouse.git"]],
    [{ ...UNKEYED_CH, source: "registry" }],
  );
  assert.deepEqual([added.own, added.keyed, added.source], [true, false, "registry"]);
  for (const source of ["config", undefined]) {
    const free = await lookup([["origin", "git@github.com:ClickHouse/ClickHouse.git"]], [{ ...UNKEYED_CH, source }]);
    assert.deepEqual([free.indexed, free.own, free.keyed], [true, false, false], String(source));
  }

  // Every other way an index is matched to a checkout names another repository.
  const others = [
    [
      "the upstream remote",
      [
        ["origin", "git@github.com:someone/ClickHouse.git"],
        ["upstream", "https://github.com/ClickHouse/ClickHouse"],
      ],
      [CH],
      NO_OVERRIDE,
      "upstream",
    ],
    [
      "another remote",
      [
        ["origin", "git@github.com:someone/ClickHouse.git"],
        ["mirror", "https://github.com/ClickHouse/ClickHouse"],
      ],
      [CH],
      NO_OVERRIDE,
      "remote:mirror",
    ],
    [
      "a fork's parent",
      [["origin", "git@github.com:someone/ClickHouse.git"]],
      [{ ...CH, matched_via: "fork_of", checkout_slug: "someone/clickhouse" }],
      NO_OVERRIDE,
      "fork_of",
    ],
    [
      "the configured repository",
      [["origin", "https://github.com/someone/unindexed.git"]],
      [CH],
      { LOOM_CODE_REPO: "ClickHouse/ClickHouse" },
      "configured",
    ],
    [
      "the same owner and name on another host",
      [["origin", "git@git.example.com:ClickHouse/ClickHouse.git"]],
      [CH],
      NO_OVERRIDE,
      "origin",
    ],
  ];
  for (const [name, remotes, rows, env, via] of others) {
    const entry = await lookup(remotes, rows, env);
    assert.equal(entry.indexed, true, name);
    assert.equal(entry.matchedVia, via, name);
    assert.equal(entry.own, false, name);
    assert.equal(ownIndexed(entry), false, name);
  }
  // A relative origin is a path on the machine: it is no candidate, so the
  // entry of that name is not indexed by it.
  const relative = await lookup([["origin", "../ClickHouse/ClickHouse"]], [CH]);
  assert.deepEqual([relative.indexed, ownIndexed(relative)], [false, false]);
  for (const none of [null, undefined, {}, { indexed: false }, { indexed: true }, { indexed: false, own: true }]) {
    assert.equal(ownIndexed(none), false, JSON.stringify(none));
  }
});

test("a lookup keeps why an index is not read, and how far a readable one is built", async () => {
  const dir = checkout([["origin", "git@github.com:ClickHouse/ClickHouse.git"]]);
  const ask = async (rows, token = "t") => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-reason-"));
    return (await lookupIndexedRepo(dir, { env: NO_OVERRIDE, token, post: server(rows).post, tmp })).entry;
  };
  const refused = { ...CH, readable: false, unreadable_reason: "not_member", join_policy: "open", my_status: "none" };
  const miss = await ask([refused]);
  assert.equal(miss.indexed, false);
  assert.deepEqual(miss.unreadable, {
    repo: "ClickHouse/ClickHouse",
    namespace: "code-clickhouse",
    reason: "not_member",
    joinPolicy: "open",
    standing: "none",
    delegated: false,
  });
  // A token with a `creator` claim acts by that account's grants, which the line then names.
  const jwt = (c) => `h.${Buffer.from(JSON.stringify(c)).toString("base64url")}.s`;
  assert.equal((await ask([refused], jwt({ sub: "sa:t", creator: "ann" }))).unreadable.delegated, true);
  // One minted for its creator's own subject: its standing is that account's, request included.
  assert.equal((await ask([refused], jwt({ sub: "ann", creator: "ann" }))).unreadable.delegated, false);
  assert.equal("unreadable" in (await ask([])), false);
  // A repository configured by its bare name is found by the last segment of the entry's name.
  const bare = candidateLookupOutcome({ repos: [refused] }, [
    { slug: "clickhouse", via: "configured", name: "ClickHouse" },
  ]);
  assert.equal(bare.unreadable.namespace, "code-clickhouse");
  // A row for another repository says nothing about this checkout.
  assert.equal("unreadable" in (await ask([{ ...refused, repo: "other/repo" }])), false);

  const building = await ask([{ ...CH, stage: "embedding", searchable: false, embedding_coverage: 0.62 }]);
  assert.deepEqual([building.stage, building.searchable, building.coverage], ["embedding", false, 0.62]);
  assert.equal(indexStanding(building), "building");
  // An operator's entry names no stage and is ready unless the server says its vector leg is not.
  const ready = await ask([CH]);
  assert.deepEqual([ready.stage, ready.searchable, ready.coverage], ["", true, 1]);
  assert.equal(indexStanding(ready), "ready");
  assert.equal(indexStanding({ stage: "ready", searchable: true }), "ready");
  assert.equal(indexStanding({ stage: "", searchable: false }), "building");
  assert.equal(indexStanding({ stage: "error", searchable: true }), "error");
  for (const stage of ["queued", "cloning", "indexing", "embedding"]) {
    assert.equal(indexStanding({ stage, searchable: true }), "building", stage);
  }
});

test("a lookup's answer is kept for the server asked and the token it was asked with", async () => {
  const dir = checkout([["origin", "git@github.com:ClickHouse/ClickHouse.git"]]);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-asked-"));
  const a = { serverUrl: "https://a.example", token: "t" };
  const b = { serverUrl: "https://b.example", token: "t" };
  const other = { serverUrl: "https://a.example", token: "u" };
  // Server A holds the repository.
  const listed = [{ ...CH, repo_key: "github.com/clickhouse/clickhouse" }];
  await lookupIndexedRepo(dir, { env: NO_OVERRIDE, ...a, post: server(listed).post, tmp });
  assert.equal(readCache(dir, Date.now(), tmp, a).own, true);
  // Neither a session on server B nor another principal on A reads that answer.
  assert.equal(readCache(dir, Date.now(), tmp, b), null);
  assert.equal(readCache(dir, Date.now(), tmp, other), null);
  // Their own lookups ask their own server, and each answer has its own file.
  const onB = server([]);
  const fromB = await resolveIndexedRepo(dir, { env: NO_OVERRIDE, ...b, post: onB.post, tmp });
  assert.equal(fromB.indexed, false);
  assert.equal(onB.calls.length, 1);
  assert.equal(readCache(dir, Date.now(), tmp, a).own, true, "A's answer is as it was");
  assert.equal(readCache(dir, Date.now(), tmp, b).indexed, false);
  const files = new Set([a, b, other].map((asked) => cachePathFor(dir, tmp, asked)));
  assert.equal(files.size, 3);
  // The request went to the server named, with the token named.
  const sent = [];
  const post = async (op, body, opts) => {
    sent.push(opts);
    return op === "code.repos" ? { repos: [] } : {};
  };
  await lookupIndexedRepo(dir, { env: NO_OVERRIDE, ...other, post, tmp });
  assert.equal(sent[0].serverUrl, "https://a.example");
  assert.equal(sent[0].token, "u");
});

// The bounds the server takes a lookup at: tests/unit/test_plugin_agrees_with_server.py
// holds the server's input model to the same table.
const BOUNDS = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/repo_reference_rows.json", import.meta.url), "utf8"),
).bounds;

test("a checkout is asked about at most eight repositories, origin, upstream and the configured one among them", async () => {
  assert.equal(LOOKUP_ENTRIES_MAX, BOUNDS.lookup_entries);
  assert.equal(LOOKUP_ENTRY_CHARS_MAX, BOUNDS.lookup_entry_chars);
  const url = (owner, name) => `https://git.example/${owner}/${name}.git`;
  const half = BOUNDS.lookup_entry_chars / 2;
  // An `owner/name` one character over what an entry holds, and one exactly at it.
  const over = ["o".repeat(half), "n".repeat(half)];
  const most = ["o".repeat(half - 1), "n".repeat(half)];
  const dir = checkout([
    ["a1", url(...over)],
    ["a2", url(...most)],
    ...[3, 4, 5, 6, 7, 8].map((i) => [`a${i}`, url(`team${i}`, "api")]),
    ["upstream", url("upstream", "api")],
    ["origin", url("acme", "api")],
  ]);
  const env = { LOOM_CODE_REPO: "acme/configured" };
  const candidates = checkoutRemotes(dir, env);
  // The match order, without the remote no entry holds and the last two of `git remote`.
  assert.deepEqual(
    candidates.map((c) => c.via),
    ["origin", "upstream", "remote:a2", "remote:a3", "remote:a4", "remote:a5", "remote:a6", "configured"],
  );
  assert.equal(candidates[2].stated, most.join("/"));
  assert.equal(candidates.at(-1).slug, "acme/configured");

  // A request the server refuses reads as no answer.
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op !== "code.repos") return { path_prefixes: [], git_head: "abc", fast_tier_lag: 0 };
    const refused =
      body.repos.length > BOUNDS.lookup_entries ||
      body.repos.some((entry) => [...entry].length > BOUNDS.lookup_entry_chars);
    const row = { repo: "git.example/acme/api", org: "acme", namespace: "code-api", branch: "master" };
    return refused ? null : { repos: [row] };
  };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-fork-cache-"));
  const { entry, remotes } = await lookupIndexedRepo(dir, { env, token: "t", post, tmp });
  assert.deepEqual(remotes, candidates);
  assert.deepEqual(
    calls[0][1].repos,
    candidates.map((c) => c.stated),
  );
  // The lookup is answered: the origin's index, not an entry to ask again.
  assert.equal(entry.unresolved, undefined);
  assert.equal(entry.indexed, true);
  assert.equal(entry.namespace, "code-api");
  assert.equal(entry.matchedVia, "origin");
  // A line that names the candidates names the ones asked.
  const line = notIndexedLine(candidates);
  assert.match(line, /^# Loom code index: acme\/api \(nor upstream\/api, /);
  assert.doesNotMatch(line, /team7|team8/);
  assert.equal(line.includes(over.join("/")), false);

  // A remote that is the configured repository is kept as the configured one is.
  const kept = checkoutRemotes(dir, { LOOM_CODE_REPO: "team8/api" });
  assert.deepEqual(
    kept.map((c) => c.via),
    ["origin", "upstream", "remote:a2", "remote:a3", "remote:a4", "remote:a5", "remote:a6", "remote:a8"],
  );

  // An entry is counted in characters as the server counts them: one outside
  // the BMP is one. The remote is written to the config file, so no shell
  // carries the characters.
  const wide = ["\u{1d400}".repeat(half - 1), "\u{1d400}".repeat(half)];
  assert.equal(wide.join("/").length, 2 * BOUNDS.lookup_entry_chars - 1);
  const wideDir = checkout([]);
  fs.appendFileSync(path.join(wideDir, ".git", "config"), `[remote "origin"]\n\turl = ${url(...wide)}\n`);
  assert.deepEqual(
    checkoutRemotes(wideDir, NO_OVERRIDE).map((c) => c.stated),
    [wide.join("/")],
  );
});

test("of a fork and its original under one name, the checkout's own key wins over the name", () => {
  const row = (namespace, key) => ({ repo: "org/app", namespace, branch: "main", repo_key: key, source: "config" });
  const original = row("code-app", "github.com/org/app");
  const fork = row("code-app-fork", "github.com/me/app");
  for (const repos of [
    [fork, original],
    [original, fork],
  ]) {
    const hit = repoLookupOutcome({ repos }, "org/app", "main", "github.com/org/app").hit;
    assert.equal(hit.namespace, "code-app");
  }
});

test("a checkout finds the entry of its own remote, whatever the entry's name", async () => {
  const row = (namespace, key, repo = "org/app") => ({
    repo,
    org: "o",
    namespace,
    branch: "main",
    repo_key: key,
    source: "config",
    primary_namespace: namespace,
  });
  const lookupRemotes = async (remotes, repos) => {
    const dir = checkout(remotes, "main");
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-remote-first-"));
    const asked = { env: NO_OVERRIDE, token: "t", post: server(repos).post, tmp };
    const { entry } = await lookupIndexedRepo(dir, asked);
    return { entry, scope: { org: "o", namespace: "me" } };
  };
  const original = row("code-app", "github.com/org/app");
  const fork = row("code-app-fork", "github.com/me/app");
  const origin = ["origin", "git@github.com:me/app.git"];
  const upstream = ["upstream", "git@github.com:org/app.git"];
  const cases = [
    [[origin, upstream], "code-app-fork"],
    [[origin], "code-app-fork"],
    [[["origin", upstream[1]]], "code-app"],
  ];
  for (const repos of [
    [fork, original],
    [original, fork],
  ]) {
    for (const [remotes, namespace] of cases) {
      const { entry, scope } = await lookupRemotes(remotes, repos);
      assert.equal(entry.namespace, namespace);
      assert.equal(teamRulesNamespace(entry, scope), namespace);
    }
  }
  // A freely named fork beside the upstream the server lists by name.
  const freely = row("code-mine", "github.com/me/app", "tools/mine");
  assert.equal((await lookupRemotes([origin, upstream], [original, freely])).entry.namespace, "code-mine");
  // The closed fork is the refused one, not the closed original listed before it.
  const closed = (r) => ({ ...r, readable: false });
  const out = candidateLookupOutcome({ repos: [closed(original), closed(freely)] }, [
    { slug: "me/app", via: "origin", at: "github.com/me/app" },
  ]);
  assert.equal(out.unreadable.namespace, "code-mine");
});
