// repo-scope — which indexed repository is this checkout? One resolver for
// the code shunt (PreToolUse), the session-start primer and the MCP headers
// helper, so the three agree on the namespace and share one
// cache file: $TMPDIR/loom-shunt-<sha1(root)[0:12]>.json.
//
// Entry shape: {ts, indexed:false} | {ts, indexed:false, unresolved:true} |
// {ts, indexed:false, unreadable} | {ts, indexed:true, org, namespace, repo,
// branch, prefixes, asOf, fetchedAt, status}. `unreadable` is an index the
// server lists to the caller without read access (`unreadableOf`).
// A definite answer is trusted CACHE_TTL_MS; an unresolved one (the server
// did not answer) UNRESOLVED_TTL_MS, then the next caller retries.
//
// One process asks at a time (`lookupIndexedRepo`): a session's first hook
// and its MCP headers helper start in the same instant with nothing cached,
// and the second takes the first's answer from the cache.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { checkoutStatePath, git, postBounded, resolveCodeRepo, resolveToken, shuntCachePath } from "./loom-client.mjs";
import { remoteOwnerName, repoSlug } from "./code-shunt.mjs";
import { readJsonFile, readPrivateFile, removeFile, writeJsonFile } from "./tmp-state.mjs";

export const CACHE_TTL_MS = 10 * 60 * 1000;
/** The repository lookup (`code.repos` + `code.index_status`)
 *  runs once per cache window, so it gets its own bound — long enough for a
 *  listing the server takes 1–2 s to build plus a remote round trip — where
 *  the per-tool-call hooks keep the 3 s default. `LOOM_SHUNT_RESOLVE_TIMEOUT_MS`. */
export const DEFAULT_RESOLVE_TIMEOUT_MS = 8000;
/** How long a cache entry that records "the lookup did not answer" is trusted
 *  before the next tool call retries. Seconds, not the ten minutes a definite
 *  answer gets: a lookup that ran out of time must not be cached as "not
 *  indexed" for ten minutes, or every read passes on a false premise. */
export const UNRESOLVED_TTL_MS = 60 * 1000;

/** Is a cached repository entry still current at `now`? An `unresolved`
 *  entry ages out after `unresolvedTtlMs`; a definite one after `ttlMs`. */
export function cacheIsFresh(entry, now, ttlMs, unresolvedTtlMs = UNRESOLVED_TTL_MS) {
  if (!entry || typeof entry.ts !== "number") return false;
  return now - entry.ts < (entry.unresolved ? unresolvedTtlMs : ttlMs);
}

/** A `code.repos` row's repository as a candidate's key: the last two
 *  segments of its `repo`, lower-cased, as the server's `repo_slug` reduces
 *  it. `repo` is owner/name on GitHub and <host>/<path> on any other host. */
function rowSlug(row) {
  const parts = String((row && row.repo) || "")
    .trim()
    .replace(/\/+$/, "")
    .replace(/\.git$/, "")
    .split(/[:/]/)
    .filter(Boolean);
  return parts.length >= 2 ? parts.slice(-2).join("/").toLowerCase() : "";
}

/** What a `code.repos` answer says about `slug` (lowercase owner/name):
 *  `{ unresolved: true }` when the call did not answer (null, no `repos`
 *  array) — the caller must not treat that as "not indexed";
 *  `{ hit }` for the first readable entry whose repo is the slug;
 *  `{ indexed: false }` when the listing answered and holds no such entry. */
export function repoLookupOutcome(repos, slug, branch = "") {
  if (repos == null || !Array.isArray(repos.repos)) return { unresolved: true };
  const readable = repos.repos.filter((r) => r && r.readable !== false);
  let mine = readable.filter((r) => rowSlug(r) === slug);
  if (!mine.length && !slug.includes("/")) {
    // A bare name (`loom`) matches the one readable repository of that name;
    // two owners with the name match neither — say owner/name then.
    mine = readable.filter(
      (r) =>
        String(r.repo || "")
          .toLowerCase()
          .split("/")
          .pop() === slug,
    );
    if (new Set(mine.map((r) => String(r.repo).toLowerCase())).size !== 1) mine = [];
  }
  if (mine.length === 0) return { indexed: false };
  return { hit: branchRow(mine, branch) };
}

/** Of one repository's rows, the checkout's branch's own index; else the
 *  base branch's, else the first. */
function branchRow(rows, branch) {
  const b = String(branch || "").toLowerCase();
  const byBranch = (name) => rows.find((r) => String(r.branch || "").toLowerCase() === name);
  return (b && byBranch(b)) || byBranch("master") || byBranch("main") || rows[0];
}

/** What a `code.repos` answer to the checkout's candidate
 *  list says. `remotes` is `checkoutRemotes()`'s [{slug, via}]. The first
 *  candidate with a readable entry wins (`via` = its remote: origin |
 *  upstream | remote:<name> | override); else a row the server matched as
 *  `fork_of` a candidate names the upstream (`via: "fork_of"`). The hit's
 *  branch is picked exactly as `repoLookupOutcome` does, so
 *  a fork's feature branch reads the upstream's default-branch index.
 *  With nothing readable, the first candidate the server lists to the caller
 *  without read access is `unreadable`, its row picked by branch the same way.
 *  Returns `{ unresolved }`, `{ indexed: false }`, `{ indexed: false, unreadable }`
 *  or `{ hit, via, checkoutSlug, matchedSlug }`. */
export function candidateLookupOutcome(repos, remotes, branch = "") {
  if (repos == null || !Array.isArray(repos.repos)) return { unresolved: true };
  for (const r of remotes || []) {
    const o = repoLookupOutcome(repos, r.slug, branch);
    if (o.hit) return { hit: o.hit, via: r.via, checkoutSlug: r.slug, matchedSlug: r.slug };
  }
  const fork = repos.repos.find((r) => r && r.matched_via === "fork_of" && r.readable !== false);
  const up = fork ? rowSlug(fork) : "";
  const o = up ? repoLookupOutcome(repos, up, branch) : { indexed: false };
  if (o.hit) return { hit: o.hit, via: "fork_of", checkoutSlug: String(fork.checkout_slug || ""), matchedSlug: up };
  for (const r of remotes || []) {
    const listed = repos.repos.filter((x) => x && x.readable === false && rowSlug(x) === r.slug);
    if (listed.length) return { indexed: false, unreadable: branchRow(listed, branch) };
  }
  return { indexed: false };
}

/** What the primer says of a `code.repos` row listed without read access:
 *  the index's name and the server's own words for what the caller lacks. */
function unreadableOf(row) {
  return {
    repo: String(row.repo || ""),
    namespace: String(row.namespace || ""),
    joinPolicy: String(row.join_policy || ""),
    myStatus: String(row.my_status || ""),
    reason: String(row.unreadable_reason || ""),
  };
}

/** The least time `code.index_status` gets when `code.repos` used most of
 *  the lookup's budget; a hit without a status keeps the listing's commit. */
const MIN_STATUS_MS = 500;
/** The header the MCP connection carries: `org/namespace`. */
export const SCOPE_HEADER = "X-Loom-Code-Scope";

export function resolveTimeoutMs(env = process.env) {
  const n = Number(env.LOOM_SHUNT_RESOLVE_TIMEOUT_MS || DEFAULT_RESOLVE_TIMEOUT_MS);
  return Math.max(1000, Number.isFinite(n) && n > 0 ? n : DEFAULT_RESOLVE_TIMEOUT_MS);
}

/** The cache key for a session: the checkout's root, or — outside a checkout
 *  — the named repository (`resolveCodeRepo`), so the hooks and the MCP
 *  headers helper still share one entry. null when neither exists. */
export function scopeKey(root, env = process.env) {
  if (root) return root;
  const named = resolveCodeRepo(env);
  return named ? `code-repo:${named.toLowerCase()}` : null;
}

export function cachePathFor(root, tmp = os.tmpdir()) {
  return shuntCachePath(root, tmp);
}

/** The cached entry for `root` when it is still fresh at `now`, else null. */
export function readCache(root, now = Date.now(), tmp = os.tmpdir()) {
  try {
    const c = JSON.parse(readPrivateFile(cachePathFor(root, tmp)));
    return cacheIsFresh(c, now, CACHE_TTL_MS) ? c : null;
  } catch {
    return null;
  }
}

/** The nearest directory above `cwd` with a `.git` entry, found without
 *  starting git: the checkout's root for a hook that runs on every shell
 *  command. null outside a checkout. */
function checkoutDir(cwd) {
  for (let dir = path.resolve(String(cwd || ".")); ; dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, ".git"))) return dir;
    if (dir === path.dirname(dir)) return null;
  }
}

/** True when the shared cache holds a fresh, definite answer that the
 *  checkout around `cwd` (`checkoutDir`) is not indexed. Where git would name
 *  another root, or nothing has looked the checkout up yet, there is no entry
 *  and the answer is false. */
export function cachedUnindexed(cwd, { now = Date.now(), tmp = os.tmpdir() } = {}) {
  const dir = checkoutDir(cwd);
  const entry = dir && readCache(dir, now, tmp);
  return Boolean(entry && !entry.indexed && !entry.unresolved);
}

/** True when the checkout around `cwd` (`checkoutDir`) has no fresh entry in
 *  the shared cache, so its next lookup asks the server. False outside a
 *  checkout, which has nothing to look up. */
export function lookupDue(cwd, { now = Date.now(), tmp = os.tmpdir() } = {}) {
  const dir = checkoutDir(cwd);
  return Boolean(dir) && !readCache(dir, now, tmp);
}

export function writeCache(root, entry, tmp = os.tmpdir()) {
  writeJsonFile(cachePathFor(root, tmp), entry); // tmp not writable: fine
}

/** The MCP header for an indexed entry, {} otherwise. */
export function scopeHeader(entry) {
  if (!entry || !entry.indexed || !entry.org || !entry.namespace) return {};
  return { [SCOPE_HEADER]: `${entry.org}/${entry.namespace}` };
}

// --- what the connection carries ------------------------------------------------
// The headers helper notes the scope it gave the checkout's MCP connection
// ("" for none), and the SessionStart hook, which cannot see the connection,
// reads the note to tell whether its session has to be told the namespace.

/** A note older than this is another session's connection. */
export const HEADER_NOTE_MS = 15 * 1000;
/** How long the hook waits for the note: the helper takes the hook's answer
 *  from the cache within one poll of a shared lookup, and notes it at once. */
const HEADER_NOTE_WAIT_MS = 3 * 20;

function headerNotePath(key, tmp) {
  return checkoutStatePath("mcp-scope", key, tmp);
}

/** Note that the checkout's connection was given `entry`'s scope, or none. */
export function noteHeaderScope(key, entry, { tmp = os.tmpdir(), now = Date.now() } = {}) {
  writeJsonFile(headerNotePath(key, tmp), { scope: scopeHeader(entry)[SCOPE_HEADER] || "", at: now });
}

/** Whether a connection made in the last HEADER_NOTE_MS carries `entry`'s
 *  scope: the helper's note for the checkout says so. */
export function headerCarries(key, entry, { tmp = os.tmpdir(), now = Date.now() } = {}) {
  const scope = scopeHeader(entry)[SCOPE_HEADER];
  const note = readJsonFile(headerNotePath(key, tmp), {});
  const age = now - Number(note.at);
  return Boolean(scope) && note.scope === scope && age >= 0 && age < HEADER_NOTE_MS;
}

/** `headerCarries`, waited for a moment: a helper that takes this process's
 *  answer from the cache notes it a poll later. */
export async function awaitHeaderCarries(key, entry, { tmp = os.tmpdir() } = {}) {
  const deadline = Date.now() + HEADER_NOTE_WAIT_MS;
  for (;;) {
    if (headerCarries(key, entry, { tmp })) return true;
    if (Date.now() >= deadline) return false;
    await new Promise((r) => setTimeout(r, 10));
  }
}

/** One `git remote -v` line's name and fetch URL. */
function remoteLines(root) {
  const out = [];
  for (const line of git(["remote", "-v"], root).split("\n")) {
    const m = line.match(/^(\S+)\s+(\S+)\s+\(fetch\)$/);
    if (m && !out.some((r) => r.name === m[1])) out.push({ name: m[1], url: m[2] });
  }
  return out;
}

/**
 * The checkout's repository candidates, in match order, as
 * [{slug, via, name}]: `origin`, then `upstream`, then every other remote in
 * `git remote` order (via "remote:<name>"), then the configured repository
 * (`resolveCodeRepo`: LOOM_CODE_REPO, the `code_repo` option or config key;
 * via "configured"). The first readable candidate wins, so a checkout's own
 * index comes first and the configured repository serves a session outside
 * any checkout, or one whose checkout has no index. Slugs are lower-case
 * owner/name, or a bare name (`loom`) as configured; de-duplicated; one
 * bounded git call, none outside a checkout.
 */
export function checkoutRemotes(root, env = process.env) {
  const out = root ? gitRemotes(root) : [];
  const configured = resolveCodeRepo(env);
  if (configured) {
    const slug = repoSlug(configured) || configured.toLowerCase().replace(/\.git$/, "");
    if (!out.some((c) => c.slug === slug)) {
      out.push({ slug, via: "configured", name: remoteOwnerName(configured) || configured });
    }
  }
  return out;
}

/** The checkout's own remotes as candidates (see `checkoutRemotes`). */
function gitRemotes(root) {
  const lines = remoteLines(root);
  const rank = (n) => (n === "origin" ? 0 : n === "upstream" ? 1 : 2);
  const ordered = lines.map((r, i) => ({ ...r, i })).sort((a, b) => rank(a.name) - rank(b.name) || a.i - b.i);
  const out = [];
  for (const r of ordered) {
    const slug = repoSlug(r.url);
    if (!slug || out.some((c) => c.slug === slug)) continue;
    const via = r.name === "origin" || r.name === "upstream" ? r.name : `remote:${r.name}`;
    out.push({ slug, via, name: remoteOwnerName(r.url) });
  }
  return out;
}

/** The candidate slugs alone (see `checkoutRemotes`). */
export function checkoutRepoSlugs(root, env = process.env) {
  return checkoutRemotes(root, env).map((r) => r.slug);
}

/** The cache entry for a resolved hit, with how it matched. */
function hitEntry(ts, match, st) {
  const hit = match.hit;
  return {
    ts,
    indexed: true,
    org: hit.org,
    namespace: hit.namespace,
    repo: hit.repo || "",
    branch: hit.branch || "",
    prefixes: st?.path_prefixes || [],
    asOf: st?.git_head || hit.git_head || "",
    fetchedAt: st?.clone_fetched_at || "",
    matchedVia: match.via || "",
    checkoutSlug: match.checkoutSlug || "",
    primaryNamespace: primaryNamespaceOf(hit),
    // What the primer reads of the status answer, kept for a process that
    // takes this entry from the cache; null when the server did not answer it.
    status: st
      ? {
          repo: typeof st.repo === "string" ? st.repo : "",
          git_head: st.git_head || "",
          clone_fetched_at: st.clone_fetched_at || "",
          fetch_overdue: st.fetch_overdue === true,
        }
      : null,
  };
}

// --- one lookup at a time -------------------------------------------------------
// A claim is a file that says which process is asking about a checkout, and
// until when. It is taken with an exclusive create, so of two processes that
// start together one asks and the other waits for the cache entry.
const CLAIM_POLL_MS = 20;
/** Past the asker's own bound: its last request may still be answered. */
const CLAIM_GRACE_MS = 500;
/** No lookup is given longer, so a claim that says more is not one of ours. */
const CLAIM_MAX_MS = 60 * 1000;
/** A hit this young is the session's own: its headers helper and its first
 *  hook start together, and the one that asks second takes the first's
 *  answer even when the first has already finished. A miss is asked again. */
const RECENT_HIT_MS = 5000;

function claimPath(key, tmp) {
  return checkoutStatePath("lookup", key, tmp);
}

/** Whether the claim at `file` is held: its time has not passed and its
 *  process is still running. */
function claimHeld(file) {
  const claim = readJsonFile(file, {});
  const left = Number(claim.until) - Date.now();
  if (!(left > 0 && left <= CLAIM_MAX_MS)) return false;
  try {
    process.kill(Number(claim.pid), 0);
    return true;
  } catch {
    // No such process, or one of another user under a reused id: the asker is gone.
    return false;
  }
}

/**
 * Remove the claim of `key` if it is still `dead`, the claim this process
 * read there as left by one that died. Two processes can read the same dead
 * claim, and the second would remove the live one the first has created
 * since. So the file is moved aside, which one process alone can do to it,
 * and anything but that dead claim goes back, unless a third process has
 * taken the lookup meanwhile.
 */
export function dropClaim(key, dead, tmp = os.tmpdir()) {
  const file = claimPath(key, tmp);
  const aside = checkoutStatePath(`lookup-aside-${process.pid}`, key, tmp);
  try {
    fs.renameSync(file, aside);
    const moved = readJsonFile(aside, null);
    if (!moved || moved.pid !== dead.pid || moved.until !== dead.until) fs.linkSync(aside, file);
  } catch {
    // Gone already, or taken again: the exclusive create decides.
  }
  removeFile(aside);
}

/** Take the lookup of `key` for `ms`: true when this process holds it. */
function takeClaim(key, ms, tmp) {
  const file = claimPath(key, tmp);
  if (claimHeld(file)) return false;
  // A claim that reads as one and is not held was left by a process that
  // died: it is replaced. A file that does not read (a claim being written,
  // a file that is not ours) is left, and the create below fails on it.
  const dead = readJsonFile(file, null);
  if (dead) dropClaim(key, dead, tmp);
  try {
    // An exclusive create follows no link and replaces no file.
    const until = Date.now() + Math.min(ms, CLAIM_MAX_MS - CLAIM_GRACE_MS) + CLAIM_GRACE_MS;
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid, until }), { flag: "wx", mode: 0o600 });
    return true;
  } catch {
    // Another process took it in between, or tmp cannot be written.
    return false;
  }
}

/** The entry another process's lookup of `key` writes, waited for while that
 *  process holds its claim and until `deadline`: an entry written since
 *  `since`, so not one an earlier lookup left. null when no definite answer
 *  came, and this process asks for itself. The claim is read after the first
 *  wait: one being written in this instant does not read as held yet. */
async function awaitedEntry(key, { since, deadline, tmp }) {
  const file = claimPath(key, tmp);
  for (let waited = false; ; waited = true) {
    const entry = readCache(key, Date.now(), tmp);
    if (entry && !entry.unresolved && entry.ts >= since) return entry;
    if (Date.now() >= deadline || (waited && !claimHeld(file))) return null;
    await new Promise((r) => setTimeout(r, CLAIM_POLL_MS));
  }
}

/**
 * One lookup for the checkout at `root`: one `code.repos` naming the
 * checkout's candidates, then one `code.index_status` for the hit. Writes
 * the shared cache. Returns {entry, status, remotes}; `status` is what the
 * entry keeps of the status answer.
 *
 * It takes no entry cached before the call, except a hit of the last few
 * seconds (RECENT_HIT_MS). While another process is asking about the same
 * checkout it waits for that answer instead of asking again, no longer than
 * its own bound, and asks when none came.
 */
export async function lookupIndexedRepo(root, opts = {}) {
  const { env = process.env, tmp = os.tmpdir() } = opts;
  const remotes = checkoutRemotes(root, env);
  const key = scopeKey(root, env);
  const bearer = opts.token === undefined ? resolveToken() : opts.token;
  // Without a candidate or a token nothing is asked, so there is nothing to share.
  if (!key || !remotes.length || !bearer) return askIndexedRepo(root, remotes, bearer, opts);
  const since = Date.now();
  const recent = readCache(key, since, tmp);
  if (recent?.indexed && since - recent.ts < RECENT_HIT_MS) {
    return { entry: recent, status: recent.status || null, remotes };
  }
  const budget = opts.timeoutMs ?? resolveTimeoutMs(env);
  let mine = takeClaim(key, budget, tmp);
  if (!mine) {
    const entry = await awaitedEntry(key, { since, deadline: since + budget, tmp });
    if (entry) return { entry, status: entry.status || null, remotes };
    mine = takeClaim(key, budget, tmp);
  }
  try {
    const timeoutMs = Math.max(MIN_STATUS_MS, since + budget - Date.now());
    return await askIndexedRepo(root, remotes, bearer, { ...opts, timeoutMs });
  } finally {
    if (mine) removeFile(claimPath(key, tmp));
  }
}

/** The lookup's requests, and its cache write. */
async function askIndexedRepo(
  root,
  remotes,
  bearer,
  {
    env = process.env,
    now = Date.now,
    tmp = os.tmpdir(),
    consumer = "claude-code-shunt",
    post = postBounded,
    timeoutMs = undefined,
  } = {},
) {
  const slugs = remotes.map((r) => r.slug);
  const branch = root ? git(["rev-parse", "--abbrev-ref", "HEAD"], root) : "";
  let entry = { ts: now(), indexed: false };
  if (slugs.length && bearer) {
    // Name the repository so the server answers with that
    // entry alone, give the once-per-window lookup its own bound, and never
    // record a lookup that did not answer as "not indexed" — that entry is
    // `unresolved` and retried on the next call, not in ten minutes.
    // Both calls share one deadline, so a server that stalls costs the
    // caller one bound, not two.
    const budget = timeoutMs ?? resolveTimeoutMs(env);
    const deadline = Date.now() + budget;
    const full = slugs.filter((s) => s.includes("/"));
    let repos = await post("code.repos", { consumer, repos: full }, { token: bearer, timeoutMs: budget });
    let match = candidateLookupOutcome(repos, remotes, branch);
    if (!match.hit && !match.unresolved && full.length < slugs.length && full.length) {
      // A bare configured name needs the whole readable listing to match on.
      const left = Math.max(MIN_STATUS_MS, deadline - Date.now());
      repos = await post("code.repos", { consumer, repos: [] }, { token: bearer, timeoutMs: left });
      match = candidateLookupOutcome(repos, remotes, branch);
    }
    if (match.unresolved) {
      entry = { ts: now(), indexed: false, unresolved: true };
    } else if (match.hit) {
      const left = Math.max(MIN_STATUS_MS, deadline - Date.now());
      const status = await post(
        "code.index_status",
        { org: match.hit.org, namespace: match.hit.namespace, consumer },
        { token: bearer, timeoutMs: left },
      );
      entry = hitEntry(now(), match, status);
    } else {
      // Stamped when it is answered, as a hit is: a process waiting for this
      // lookup takes an entry written since it began to wait.
      entry = { ts: now(), indexed: false };
      if (match.unreadable) entry.unreadable = unreadableOf(match.unreadable);
    }
  }
  const key = scopeKey(root, env);
  if (key) writeCache(key, entry, tmp);
  return { entry, status: entry.status || null, remotes };
}

/**
 * Resolve (and cache) the indexed repository for the checkout at `root`:
 * the shared cache, else `lookupIndexedRepo`. Every hook that needs the
 * checkout's index (shunt, MCP headers, primer, blast radius, prompt pack,
 * test gate) goes through here, so they agree.
 * `post` and `token` are injectable for tests.
 */
export async function resolveIndexedRepo(root, opts = {}) {
  const key = scopeKey(root, opts.env || process.env);
  if (!key) return { ts: Date.now(), indexed: false };
  const cached = readCache(key, (opts.now || Date.now)(), opts.tmp || os.tmpdir());
  if (cached) return cached;
  return (await lookupIndexedRepo(root, opts)).entry;
}

/** The repository's primary code namespace, where its team file rules live. */
export function primaryNamespaceOf(hit) {
  return String((hit && hit.primary_namespace) || "");
}
