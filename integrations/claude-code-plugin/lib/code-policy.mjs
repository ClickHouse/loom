// The code hook's policy: one judge for every client. An adapter
// (lib/adapters/<client>.mjs) turns the client's payload into a call and the
// verdict into the client's output; this module decides, with the pure rules
// of lib/code-shunt.mjs, and hands every decision to lib/shunt-ledger.mjs.
//
// A verdict is {action: "allow" | "deny" | "rewrite", events, scope}: `events`
// holds one event per read or search judged (none for a call that is neither),
// `text` the refusal of a deny, `input` the tool input a rewrite runs with.
// A deny carries the index's answer: the declarations of the lines a read
// asked for, or a symbol's definition.
//
// The index answers only for a file unchanged since the indexed commit
// (localChanges, pathState): a file this checkout changed, in a commit or in
// its working tree, runs locally, and where that cannot be proven nothing in
// the checkout is answered. A refused call runs when repeated.
//
// Fail-open: no token, no repository or an unindexed one, a lookup the index
// did not answer in full, a file that may differ from the indexed commit, a
// targeted read, a shell command of several parts → the call runs.
// Bounds: the repository lookup (cached 10 min, 1 min when unanswered) gives
// code.repos 2 s (LOOKUP_BOUND_MS), or LOOM_SHUNT_RESOLVE_TIMEOUT_MS when
// lower, and can hold a call about 3 s; a symbol or outline answer
// 2.5 s; code.changed_paths 1.5 s and each git call 1.5 s. None runs into the
// last moments before the caller's deadline.
//
// Side effects, all in $TMPDIR: the shared repository cache
// (lib/repo-scope.mjs); per-session denial budgets for the read-window cap,
// symbol greps and tracker searches, and the whole files whose lookup gave no
// declarations (sessionStatePath "shunt-cap"); the session's answered calls
// (sessionStatePath "code-answers"); and the committed part of a checkout's
// local set and the server's changed paths ("code-local", "code-changed").

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  attributeHook,
  envSwitch,
  git,
  gitToplevel,
  pathUnder,
  planeEnabled,
  postBounded,
  postBoundedResult,
  resolveServerUrl,
} from "./loom-client.mjs";
import {
  DEFAULT_MAX_LINES,
  DEFAULT_OUTLINE_BUDGET,
  DEFAULT_READ_CAP,
  DEFINITION_KINDS,
  SYMBOL_GREP_DENIALS_PER_SYMBOL,
  capBudgetSpent,
  classifyGrep,
  classifyRead,
  declarationsInSpan,
  localFirstOn,
  readAnswer,
  readSpan,
  refusalText,
  soleDefinition,
  spendCapBudget,
  symbolAnswer,
  symbolInPattern,
} from "./code-shunt.mjs";
import { resolveTimeoutMs } from "./hook-bounds.mjs";
import { lookupDue, readCache, resolveIndexedRepo, writeCache } from "./repo-scope.mjs";
import { isCompoundCommand } from "./shell-command.mjs";
import { SHUNT_CONSUMER, estimateTokensRead, estimateTokensSaved, recordDecisions } from "./shunt-ledger.mjs";
import { readJsonFile, readSessionState, tmpStatePath, writeJsonFile, writeSessionState } from "./tmp-state.mjs";

export * from "./code-contract.mjs";

// One symbol or outline answer, asked only for a call the local rules would
// refuse. A call it does not answer runs having waited for it: once per symbol
// or whole file per session, at each over-cap read.
const LOOKUP_TIMEOUT_MS = 2500;
// No lookup runs into the last LOOKUP_MARGIN_MS before the deadline (room for
// the decision log's flush and the reply), and none starts with less than
// MIN_LOOKUP_MS to run: the call runs unanswered instead.
const LOOKUP_MARGIN_MS = 500;
const MIN_LOOKUP_MS = 200;
// The pass reason for a call whose budget spend could not be written: it passes.
const BUDGET_UNRECORDED = { reason: "budget_unrecorded" };
// A shell command of several parts is never refused: a refusal withholds every
// part. Its reads and greps are still counted as passes.
const COMPOUND_COMMAND = { reason: "compound_command" };
// The index did not answer in full, so there is nothing to refuse with.
const INDEX_UNANSWERED = { reason: "index_unanswered" };
// The developer turned the hook off: the call runs and is counted.
const SHUNT_OFF = { reason: "shunt_off" };
// The call repeats one the hook answered, or works around that answer.
const REPEAT_ALLOWED = { reason: "repeat_allowed" };
// The call runs: no event, nothing to log.
export const ALLOW = Object.freeze({ action: "allow", events: Object.freeze([]) });

/** Whether the code hook may judge anything in this process: the code plane
 *  runs, LOOM_CODE_SHUNT is not off, and the developer did not choose
 *  local-first, which stands the hook down entirely. */
export function shuntOn() {
  return planeEnabled("code") && envSwitch("LOOM_CODE_SHUNT", true) && !localFirstOn();
}

/** Whether `git config loom.codeShunt` turns the hook off in the repository
 *  at `root`: `off` or `local_first`. A git call the deadline left no time
 *  for leaves the hook on: nothing it judges then has time to be answered. */
function repositoryOff(root, deadline) {
  const v = (gitBefore(deadline, ["config", "--get", "loom.codeShunt"], root) || "").toLowerCase();
  return v === "off" || v === "local_first";
}

/** The key of the call's per-session state. */
export function sessionKey(call) {
  return call.session_id || "nosession";
}

/** How long a request may take that must end LOOKUP_MARGIN_MS before
 *  `deadline` (epoch ms): `capMs`, cut to what is left; 0 when that is under
 *  MIN_LOOKUP_MS, and the request is not made. */
export function timeLeft(deadline, capMs) {
  const left = deadline - Date.now() - LOOKUP_MARGIN_MS;
  return left >= MIN_LOOKUP_MS ? Math.min(capMs, left) : 0;
}

// One repository lookup per call: the tracker shunt and the code rules both ask.
const checkouts = new WeakMap();
// The bound a judged call gives a repository lookup the cache cannot answer
// (LOOM_SHUNT_RESOLVE_TIMEOUT_MS when lower): `code.repos` gets this long.
// The lookup's later requests get half a second each at least, and a lookup
// another process holds is waited for this long before this one asks
// (lib/repo-scope.mjs), so a lookup can hold the call about 3 s; the hook's
// 4 s deadline bounds it. Unanswered, the call runs unjudged, and the lookup
// is recorded as unresolved: asked again within a minute, and at once by a
// hook whose bound is longer (`standsFor`).
const LOOKUP_BOUND_MS = 2000;

/** The indexed repository of the call's checkout, with its `root` and `off`
 *  (the developer turned the hook off: shuntOn, or `git config
 *  loom.codeShunt`, and then only the cached entry is read, with no request);
 *  null outside a checkout or in one no index holds. `deadline` (epoch ms)
 *  bounds the git config call. Every request this process makes from here on
 *  names the call's session, prompt and tool call. */
export function indexedCheckout(call, deadline) {
  if (!checkouts.has(call)) checkouts.set(call, lookUpCheckout(call, deadline));
  return checkouts.get(call);
}

async function lookUpCheckout(call, deadline) {
  attributeHook({
    session_id: call.session_id,
    prompt_id: call.prompt_id,
    tool_use_id: call.tool_use_id,
    hook_event_name: "PreToolUse",
  });
  const root = gitToplevel(call.cwd);
  if (!root) return null;
  const off = !shuntOn() || repositoryOff(root, deadline);
  const repo = off
    ? readCache(root)
    : await resolveIndexedRepo(root, { timeoutMs: Math.min(LOOKUP_BOUND_MS, resolveTimeoutMs()) });
  return repo?.indexed ? { ...repo, root, off } : null;
}

/** Per-session counts, {key: n}: three denial budgets, over-cap reads (the
 *  file's path), symbol greps (`sym:`) and answered tracker searches (`qa:`),
 *  and the whole files whose lookup gave no declarations (`miss:`), asked
 *  about once.
 *  {} when the file is missing or refused. A denial is given only when its
 *  spend was written: when the file cannot be kept (tmp not writable, or a file
 *  planted there) the call passes as if its budget were spent, so a planted
 *  file cannot lock the agent out. */
export function readCapCounts(sessionId) {
  return readSessionState("shunt-cap", sessionId);
}

/** True when the spend was kept. */
export function writeCapCounts(sessionId, counts) {
  return writeSessionState("shunt-cap", sessionId, counts);
}

// --- unchanged since the indexed commit -------------------------------------------
// A file may be answered from the index only when its working-tree content is
// its content at the indexed commit (asOf). Take a base commit B that both the
// checkout and the server's mirror hold. A file in none of diff(B, HEAD),
// diff(B, asOf) and `git status` has worktree = HEAD = B = asOf, whatever the
// branches; a rename is listed under both names (--no-renames). B is asOf
// itself when the checkout holds it, so diff(B, asOf) is empty. Otherwise B is
// the merge base of HEAD with the indexed branch's remote ref, or HEAD, and
// the server lists diff(B, asOf) from its mirror (code.changed_paths). The
// committed part depends on commits alone and is cached; the working-tree part
// is asked per file on every call, so no cached answer lags an edit.

/** More files than this between the base and HEAD and asOf: nothing in the
 *  checkout is answered (base_diff_capped). */
export const LOCAL_DIFF_CAP = 20_000;
const SHA_RE = /^[0-9a-f]{40}$/;
const DAY_MS = 24 * 60 * 60 * 1000;
// The server does not hold a commit, or is older than this plugin: a push, a
// pull or an upgrade fixes that, so it is asked again after ten minutes.
const UNKNOWN_MS = 10 * 60 * 1000;
// No mirror, a timeout, a network or git failure: asked again after a minute.
const TRANSIENT_MS = 60 * 1000;
const CHANGED_PATHS_TIMEOUT_MS = 1500;
const GIT_TIMEOUT_MS = 1500;
// The changed-paths answers that last a minute; the others are fixed by their
// commits (a day) or wait on a push, a pull or an upgrade (ten minutes).
const TRANSIENT_CAUSES = new Set(["no_mirror", "unreachable"]);

/** How long a git call may run that ends 150 ms before `deadline`: 0 when
 *  that leaves it under 50 ms, and it is not run. */
function gitMs(deadline) {
  const timeoutMs = Math.min(GIT_TIMEOUT_MS, deadline - Date.now() - 150);
  return timeoutMs < 50 ? 0 : timeoutMs;
}

/** One git call bounded by what is left before `deadline` (gitMs): its
 *  stdout, or null when it failed, timed out or had no time to run. */
function gitBefore(deadline, args, cwd, raw = false) {
  const timeoutMs = gitMs(deadline);
  return timeoutMs ? git(args, cwd, { timeoutMs, raw, fallback: null }) : null;
}

/** The paths that differ between two commits, renames under both names; null
 *  when git failed or timed out. */
function diffNames(deadline, root, from, to) {
  const out = gitBefore(deadline, ["diff", "--name-only", "-z", "--no-renames", from, to], root, true);
  return out == null ? null : out.split("\0").filter(Boolean);
}

/** The remote ref the base is taken from: the indexed branch on the remote the
 *  entry was matched through (upstream for a fork's parent or a configured
 *  repository), on origin, on upstream, then that remote's or origin's
 *  default branch. {ref, sha}, or null when the checkout has none of them. */
function baseRef(deadline, root, entry) {
  const remote = entry.remoteName || "upstream";
  const branch = String(entry.branch || "");
  const refs = [
    ...new Set([
      ...(branch ? [remote, "origin", "upstream"].map((r) => `refs/remotes/${r}/${branch}`) : []),
      `refs/remotes/${remote}/HEAD`,
      "refs/remotes/origin/HEAD",
    ]),
  ];
  const found = new Map();
  for (const line of (
    gitBefore(deadline, ["for-each-ref", "--format=%(objectname) %(refname)", ...refs], root) || ""
  ).split("\n")) {
    const [sha, ref] = line.split(" ");
    if (ref) found.set(ref, sha);
  }
  const ref = refs.find((r) => found.has(r));
  return ref ? { ref, sha: found.get(ref) } : null;
}

/** code.changed_paths for (base, asOf): {known, reason, paths}, the reason
 *  `old_server` for a server that does not serve the op, `unreachable` for no
 *  answer. Cached in $TMPDIR per server, namespace and commit pair: a complete
 *  list (or a capped one) a day, a commit the server does not hold or an older
 *  server ten minutes, anything else a minute. null when the deadline left no
 *  time to ask. */
async function changedPaths(entry, base, asOf, { deadline, now, post, tmp }) {
  const key = `${resolveServerUrl()}|${entry.org || ""}/${entry.namespace}|${base}|${asOf}`;
  const file = tmpStatePath("code-changed", key, { tmp });
  const cached = readJsonFile(file, null);
  if (cached && cached.expires > now() && cached.answer) return cached.answer;
  const timeoutMs = Math.min(CHANGED_PATHS_TIMEOUT_MS, deadline - Date.now() - 300);
  if (timeoutMs <= 0) return null;
  const res = await post(
    "code.changed_paths",
    { org: entry.org || "", namespace: entry.namespace, base_commit: base, as_of: asOf, consumer: SHUNT_CONSUMER },
    { timeoutMs },
  );
  const body = res.status === 200 && res.body && typeof res.body === "object" ? res.body : null;
  let answer;
  if (body?.known === true && Array.isArray(body.paths)) answer = { known: true, reason: "", paths: body.paths };
  else if (body?.reason) answer = { known: false, reason: String(body.reason), paths: [] };
  else answer = { known: false, reason: res.status === 404 ? "old_server" : "unreachable", paths: [] };
  const ttl =
    answer.known || answer.reason === "capped"
      ? DAY_MS
      : TRANSIENT_CAUSES.has(answer.reason)
        ? TRANSIENT_MS
        : UNKNOWN_MS;
  writeJsonFile(file, { expires: now() + ttl, answer });
  return answer;
}

/**
 * The committed part of the local set of the checkout at `root` against the
 * indexed commit of `entry` (its repository entry):
 * {v, root, head, asOf, mode, base, ref, remoteSha, committed, reason, cause,
 * expires, committedSet}. `mode` is `local` (asOf is in the checkout's
 * history: base asOf), `server` (the server listed what changed between the
 * base and asOf), `unknown` (no base both hold, or nobody could tell: every
 * file runs with index_base_unknown, `cause` saying why) or `capped` (more
 * than `cap` files: base_diff_capped). `ref` and `remoteSha` name the remote
 * ref the base came from.
 *
 * Cached per (root, HEAD, asOf) in $TMPDIR: a day when built from commits
 * alone, ten minutes for a commit the server does not hold, a minute for a
 * failure. A cached server answer is kept only while its remote ref has not
 * moved. A git call or request the deadline left no time for makes the state
 * `unknown` with cause `no_time`, not kept: the call runs unanswered
 * (localReason). opts: {deadline, now, post, cap, tmp}, all for tests but
 * `deadline`.
 */
export async function localChanges(root, entry, opts = {}) {
  const {
    deadline = Date.now() + 2500,
    now = Date.now,
    post = postBoundedResult,
    cap = LOCAL_DIFF_CAP,
    tmp = os.tmpdir(),
  } = opts;
  const asOf = String(entry.asOf || "");
  const head = gitBefore(deadline, ["rev-parse", "HEAD"], root) || "";
  const state = { v: 1, root, head, asOf, mode: "unknown", base: "", ref: "", remoteSha: "", committed: [] };
  const file = tmpStatePath("code-local", `${root}|${head}|${asOf}`, { tmp });
  // The state for `fields`, kept for `ttl` ms (0: not kept).
  const done = (fields, ttl = 0) => {
    const out = { ...state, reason: "", cause: "", ...fields, expires: ttl ? now() + ttl : 0 };
    if (out.mode === "unknown") out.reason = "index_base_unknown";
    else if (out.mode === "capped") out.reason = "base_diff_capped";
    if (ttl) writeJsonFile(file, out);
    return { ...out, committedSet: new Set(out.committed) };
  };
  // A git call that ran out of time is the deadline's doing, not the checkout's.
  const noTime = () => done({ cause: "no_time" });
  if (!SHA_RE.test(head)) return gitMs(deadline) ? done({ cause: "no_head" }) : noTime();
  if (!SHA_RE.test(asOf)) return done({ cause: "as_of_unknown" });
  const cached = readJsonFile(file, null);
  if (
    cached?.v === 1 &&
    cached.expires > now() &&
    cached.root === root &&
    cached.head === head &&
    cached.asOf === asOf &&
    (!cached.ref || gitBefore(deadline, ["rev-parse", "--verify", "-q", cached.ref], root) === cached.remoteSha)
  ) {
    return { ...cached, committedSet: new Set(cached.committed) };
  }
  // Case 1: the checkout holds asOf, so git alone tells which files differ from it.
  if (gitBefore(deadline, ["cat-file", "-e", `${asOf}^{commit}`], root) != null) {
    const names = diffNames(deadline, root, asOf, "HEAD");
    if (names == null) return gitMs(deadline) ? done({ mode: "capped", cause: "git_failed" }, TRANSIENT_MS) : noTime();
    if (names.length > cap) return done({ mode: "capped", cause: "local_diff" }, DAY_MS);
    return done({ mode: "local", committed: names.sort() }, DAY_MS);
  }
  // Case 2: behind the index, a shallow clone, an unfetched branch: a base both
  // sides hold, its local diff, and the server's diff from it to asOf.
  const from = baseRef(deadline, root, entry);
  const merged = from ? gitBefore(deadline, ["merge-base", "HEAD", from.sha], root) : null;
  const base = merged && SHA_RE.test(merged) ? merged : head;
  const remote = { base, ref: from?.ref || "", remoteSha: from?.sha || "" };
  const local = base === head ? [] : diffNames(deadline, root, base, "HEAD");
  if (local == null)
    return gitMs(deadline) ? done({ ...remote, mode: "capped", cause: "git_failed" }, TRANSIENT_MS) : noTime();
  if (local.length > cap) return done({ ...remote, mode: "capped", cause: "local_diff" }, DAY_MS);
  const answer = await changedPaths(entry, base, asOf, { deadline, now, post, tmp });
  if (!answer) return noTime();
  if (answer.known) {
    const committed = [...new Set([...local, ...answer.paths.map(String)])].sort();
    if (committed.length > cap) return done({ ...remote, mode: "capped", cause: "local_diff" }, DAY_MS);
    return done({ ...remote, mode: "server", committed }, DAY_MS);
  }
  if (answer.reason === "capped") return done({ ...remote, mode: "capped", cause: "capped" }, DAY_MS);
  const ttl = TRANSIENT_CAUSES.has(answer.reason) ? TRANSIENT_MS : UNKNOWN_MS;
  return done({ ...remote, cause: answer.reason }, ttl);
}

/** `git status` of one path, ignored files included: its porcelain line ("" when
 *  the working tree matches HEAD), or null when git did not answer by `deadline`.
 *  The path is literal, so a name such as `:x.py` is not read as pathspec magic.
 *  The untracked mode is named, since git refuses `--ignored` with the
 *  `status.showUntrackedFiles=no` a configuration may set, and the call takes
 *  no optional lock, so a git command the agent runs beside it finds the index
 *  free. */
export function worktreeStatus(root, rel, deadline = Date.now() + GIT_TIMEOUT_MS + 150) {
  const args = [
    "--no-optional-locks",
    "--literal-pathspecs",
    "status",
    "--porcelain",
    "--untracked-files=normal",
    "--ignored=matching",
  ];
  return gitBefore(deadline, [...args, "-z", "--", rel], root, true);
}

/** Why `rel` runs locally under `state` (localChanges) and its `statusLine`
 *  (worktreeStatus): index_base_unknown or base_diff_capped when nothing in
 *  the checkout is answered, untracked (an ignored file too) or modified when
 *  the working tree differs from HEAD, changed_since_index when a commit since
 *  the base changed it; "" when it is unchanged since the indexed commit. */
export function pathState(state, statusLine, rel) {
  if (state.mode === "unknown") return "index_base_unknown";
  if (state.mode === "capped") return "base_diff_capped";
  if (statusLine) return statusLine.startsWith("??") || statusLine.startsWith("!!") ? "untracked" : "modified";
  return state.committedSet.has(rel) ? "changed_since_index" : "";
}

/** Why `rel` must run locally in this call (pathState), "" when it is unchanged
 *  since the indexed commit; index_unanswered when git or the server could not
 *  tell in time. */
async function localReason(job, rel) {
  const state = await job.localState();
  if (state.cause === "no_time") return INDEX_UNANSWERED.reason;
  const asked = state.mode === "local" || state.mode === "server";
  const status = asked ? worktreeStatus(job.repo.root, rel, job.deadline) : "";
  return status == null ? INDEX_UNANSWERED.reason : pathState(state, status, rel);
}

// --- repeats ----------------------------------------------------------------------
// A refusal names one way to the original call: repeat it. An answered call is
// kept in the session's answer stash for ANSWER_TTL_MS; the identical call
// again runs, and so does a whole read of a file, or a grep for a symbol,
// another call was just answered for: the agent is working around the answer.
const ANSWER_TTL_MS = 600 * 1000;
const ANSWERS_KEPT = 200;

/** The call's identity: the identical call again has the same key. A shell
 *  call's covers its whole command. */
function callKey(call) {
  let parts;
  if (call.kind === "read") {
    const { read } = call;
    parts = [
      call.client,
      call.tool,
      path.resolve(call.cwd, String(read.path)),
      read.offset ?? null,
      read.limit ?? null,
    ];
  } else if (call.kind === "grep") {
    const { grep } = call;
    const root = path.resolve(call.cwd, String(grep.path || "."));
    parts = [call.client, call.tool, grep.pattern, root, grep.glob ?? null, grep.output_mode ?? null];
  } else {
    parts = [call.client, call.tool, String(call.shell.command).trim(), path.resolve(call.shell.cwd)];
  }
  return crypto.createHash("sha1").update(JSON.stringify(parts)).digest("hex").slice(0, 16);
}

/** The session's answered calls of the last ANSWER_TTL_MS, oldest first. */
function recentAnswers(sessionId, now) {
  const rows = readSessionState("code-answers", sessionId).answers;
  return Array.isArray(rows) ? rows.filter((r) => r && now - Number(r.ts) < ANSWER_TTL_MS) : [];
}

/** Keep an answered call: {k, ts, kind, path, sym, asOf}. A failed write
 *  loses only the repeat. */
function keepAnswer(sessionId, row) {
  const answers = [...recentAnswers(sessionId, row.ts), row].slice(-ANSWERS_KEPT);
  writeSessionState("code-answers", sessionId, { v: 1, answers });
}

/**
 * The verdict on one call. `ctx.deadline` is the epoch ms by which the client
 * must have its reply; `ctx.segments` the read and search segments of a shell
 * command (parseBashBulkSegments), which the caller has already parsed;
 * `ctx.mcpTool` the adapter's name of an op's tool as the model sees it.
 */
export async function judge(call, ctx) {
  if (!planeEnabled("code")) return ALLOW;
  const shell = call.kind === "shell";
  const bulks = shell && envSwitch("LOOM_SHUNT_BASH", true) ? ctx.segments : [];
  // A shell command with no read or search in it has nothing to judge: it
  // costs no git call while the checkout's shared entry is fresh. One that has
  // lapsed is renewed here, as by any other call, while the hook is on: where
  // this hook runs before every shell command, the file context then finds it
  // fresh and waits for no lookup of its own.
  if (shell && !bulks.length && (!shuntOn() || !lookupDue(call.cwd))) return ALLOW;
  if (call.kind === "grep" && !envSwitch("LOOM_SHUNT_GREP", true)) return ALLOW;
  const repo = await indexedCheckout(call, ctx.deadline);
  // No freshness stand-down: neither commit distance nor an overdue mirror
  // fetch turns the hook off; the unchanged check decides file by file.
  if (!repo) return ALLOW;
  const sessionId = sessionKey(call);
  const key = callKey(call);
  const answers = repo.off ? [] : recentAnswers(sessionId, Date.now());
  let local;
  const job = {
    repo,
    sessionId,
    answers,
    off: repo.off,
    repeat: answers.some((r) => r.k === key),
    deadline: ctx.deadline,
    mcpTool: ctx.mcpTool,
    localState: () => (local ??= localChanges(repo.root, repo, { deadline: ctx.deadline })),
    maxLines: Number(process.env.LOOM_SHUNT_MAX_LINES || DEFAULT_MAX_LINES),
    readCap: Math.max(0, Number(process.env.LOOM_SHUNT_READ_CAP || DEFAULT_READ_CAP) || 0),
  };
  let items;
  if (call.kind === "read") items = [await readItem(job, call)];
  else if (call.kind === "grep") items = [await grepItem(job, call)];
  else items = await shellItems(job, call, bulks);
  items = items.filter(Boolean);
  const events = items.map((item) => item.event);
  const scope = { org: repo.org || "", namespace: repo.namespace || "" };
  // Only a call that is one read or one search is refused, so at most one item answers.
  const answer = items.find((item) => item.text);
  const rewrite = items.find((item) => item.input);
  if (answer) keepAnswer(sessionId, { k: key, ts: Date.now(), ...answer.answer, asOf: repo.asOf });
  await recordDecisions(scope, sessionId, events, answer?.text);
  if (answer) return { action: "deny", text: answer.text, events, scope };
  if (rewrite) return { action: "rewrite", input: rewrite.input, events, scope };
  return { action: "allow", events, scope };
}

/** One judged read or search: its event, and for an answer its refusal `text`
 *  and what the answer stash keeps of it (`answer`). */
function decided(tool, { reason, text = "", answer = null }, { tokens, path: rel = "", span = { start: 0, end: 0 } }) {
  const event = {
    decision: text ? "answered" : "ran_locally",
    reason: text ? "" : reason,
    tool,
    path: rel,
    start_line: span.start,
    end_line: span.end,
    tokens,
  };
  return text ? { event, text, answer } : { event };
}

function countLines(abs) {
  try {
    const st = fs.statSync(abs);
    if (!st.isFile()) return 0;
    if (st.size > 4 * 1024 * 1024) return Number.MAX_SAFE_INTEGER; // huge: certainly bulk
    const buf = fs.readFileSync(abs);
    let n = 0;
    for (let i = 0; i < buf.length; i++) if (buf[i] === 10) n++;
    return n + (buf.length && buf[buf.length - 1] !== 10 ? 1 : 0);
  } catch {
    return 0;
  }
}

function fileBytes(abs) {
  try {
    const st = fs.statSync(abs);
    return st.isFile() ? st.size : 0;
  } catch {
    return 0;
  }
}

/** Whether the search root at `abs` is one file; null when it does not exist. */
function isFileAt(abs) {
  try {
    return fs.statSync(abs).isFile();
  } catch {
    return null;
  }
}

/** The bound of one answer lookup. */
function lookupMs(job) {
  return timeLeft(job.deadline, LOOKUP_TIMEOUT_MS);
}

/** The index's declarations in `span` of `rel` at the entry's indexed commit:
 *  one bounded code.outline, `ask` (its kinds and token budget) on top of the
 *  request. [] when it did not answer for the whole span; null when it
 *  answered at another commit than the entry names, whose lines the unchanged
 *  proof does not cover. The entry is cached while the index moves on, so it
 *  is then expired, and the next judged call looks the repository up again. */
async function indexedDeclarations(job, rel, span, timeoutMs, ask) {
  const { repo } = job;
  if (!repo.namespace) return [];
  const outline = await postBounded(
    "code.outline",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      path: rel,
      include_lessons: false,
      consumer: SHUNT_CONSUMER,
      ...ask,
    },
    { timeoutMs },
  );
  if (outline && outline.as_of?.commit !== repo.asOf) {
    // Another process may have renewed the entry since: that one stands.
    const cached = readCache(repo.root);
    if (cached?.asOf === repo.asOf) writeCache(repo.root, { ...cached, ts: 0 });
    return null;
  }
  return declarationsInSpan(outline, span);
}

// One template argument list with no list inside it; `<=>` names an operator.
const TEMPLATE_ARGUMENTS = /<(?!=>)[^<>]*>/g;

/** The last segment of a qualified name, template arguments dropped: what the
 *  compiler and parser tiers spell alike. The compiler tier scopes a file-local
 *  name under `$anonymous_namespace_<path>` or the path, and names a member of
 *  a template without its arguments. */
function bareName(qualified) {
  let name = String(qualified || "");
  // Innermost first: `A<B<int>>` takes two passes.
  for (let was = ""; was !== name; ) {
    was = name;
    name = name.replace(TEMPLATE_ARGUMENTS, "");
  }
  return name.split("::").pop();
}

/** Whether the index's outline of the file of `d` (code.symbol's one
 *  definition), at the entry's indexed commit, lists a declaration of its bare
 *  name (bareName) at the same lines; null when the outline answered at
 *  another commit (indexedDeclarations) or there was no time to ask.
 *  code.symbol does not say which commit it read, its answer names the
 *  definition's lines, and its name can be the compiler tier's spelling of the
 *  parser's declaration. The outline lists every DEFINITION_KINDS declaration
 *  of the file, uncut. */
async function definedAtIndexedCommit(job, d) {
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return null;
  const start = Number(d.start_line);
  const end = Number(d.end_line) || start;
  const ask = { kinds: DEFINITION_KINDS, token_budget: 0 };
  const listed = await indexedDeclarations(job, String(d.path), { start, end: start }, timeoutMs, ask);
  if (listed == null) return null;
  const name = bareName(d.symbol);
  return listed.some(
    (e) => e.start_line === start && (e.end_line || start) === end && bareName(e.qualified_name) === name,
  );
}

/** The declarations a refusal of this read would list, [] when the index does
 *  not hold them all at the indexed commit. A whole file (`missKey` set) is
 *  asked about once per session: a lookup that gave none, whether the index
 *  answered with an empty or cut outline or did not answer, is kept in the
 *  counts file under that key, so an unreachable server costs each file one
 *  wait. A lookup the deadline leaves no time for is not made and not kept,
 *  and neither is an answer from another commit: the renewed entry names
 *  that commit. The counts are read again for the write: another hook of the
 *  session may have spent a budget during the lookup. */
async function readDeclarations(job, rel, span, missKey) {
  if (missKey && capBudgetSpent(readCapCounts(job.sessionId), missKey, 1)) return [];
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return [];
  const declarations = await indexedDeclarations(job, rel, span, timeoutMs, { token_budget: DEFAULT_OUTLINE_BUDGET });
  if (missKey && declarations?.length === 0) {
    writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), missKey));
  }
  return declarations || [];
}

/**
 * The item (event and refusal text) for a read-shaped call (Read tool or
 * `cat`): price, span, then the rules in order, the cheap ones first. A read
 * the shape rules would refuse runs when its file may differ from the indexed
 * commit, when it works around an answer this session just had for the file,
 * inside a `compound` command, or when the file's cap budget is spent; else it
 * is refused with the declarations of the lines asked for, or runs when the
 * index does not hold them all. `fromEnd`: the slice is the file's last
 * `limit` lines (`tail -n N`). `word` names the tool in the refusal.
 */
async function readShapedItem(job, opts) {
  const { tool, word, rel, abs, limit, fromEnd, compound } = opts;
  const lineCount = countLines(abs);
  const offset = fromEnd ? Math.max(1, lineCount - limit + 1) : opts.offset;
  const ranged = offset != null || limit != null;
  const span = readSpan({ lineCount, offset, limit });
  // What the read lets into the context: the whole file, or the span of a
  // ranged read. An answer kept that out, less the refusal's own text.
  const read = estimateTokensRead({ bytes: fileBytes(abs), lineCount, offset, limit });
  const ran = (verdict) => decided(tool, verdict, { tokens: read, path: rel, span });
  if (job.off) return ran(SHUNT_OFF);
  if (job.repeat) return ran({ reason: (await localReason(job, rel)) || REPEAT_ALLOWED.reason });
  const verdict = classifyRead(
    { prefixes: job.repo.prefixes, rel, offset, limit, lineCount, readCap: job.readCap },
    job.maxLines,
  );
  if (verdict.reason !== "hit") return ran(verdict);
  const local = await localReason(job, rel);
  if (local) return ran({ reason: local });
  if (!ranged && job.answers.some((r) => r.kind === "read" && r.path === rel)) return ran(REPEAT_ALLOWED);
  if (compound) return ran(COMPOUND_COMMAND);
  if (verdict.capped && capBudgetSpent(readCapCounts(job.sessionId), rel)) return ran({ reason: "cap_spent" });
  const declarations = await readDeclarations(
    job,
    rel,
    ranged ? span : { start: 1, end: lineCount },
    ranged ? "" : `miss:${rel}`,
  );
  if (!declarations.length) return ran(INDEX_UNANSWERED);
  if (verdict.capped && !writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), rel)))
    return ran(BUDGET_UNRECORDED);
  const { asOf, namespace } = job.repo;
  const answer = readAnswer({
    path: rel,
    lineCount,
    sha: asOf,
    namespace,
    declarations,
    mcpTool: job.mcpTool,
    ...(verdict.capped ? { span, cap: job.readCap } : {}),
  });
  const text = refusalText({ sha: asOf, tool: word, path: rel, answer });
  const tokens = Math.max(0, read - estimateTokensSaved(text.length));
  return decided(
    tool,
    { reason: "hit", text, answer: { kind: "read", path: rel, sym: "" } },
    { tokens, path: rel, span },
  );
}

/**
 * The verdict on a grep: `ctx` = {rel, isFile, pattern, outputMode, files}. A
 * one-file grep for a symbol is refused with the symbol's one definition, once
 * per symbol per session (the spend shares the read-cap counts under `sym:`),
 * when the grepped files and the definition's file are unchanged since the
 * indexed commit and the definition's file's outline at that commit lists it
 * at the same lines. It runs when it works around an answer this session just
 * had for the symbol, inside a `compound` command, and when the index holds no
 * single definition or does not answer in time; a lookup or confirming outline
 * the deadline leaves no time for spends nothing, and neither does an outline
 * read at another commit: the renewed entry gets the symbol's answer. A
 * verdict that a changed file decided names it as `path`. `word` names the
 * tool in the refusal.
 */
async function grepVerdict(job, ctx, { compound, word }) {
  const symbol = ctx.isFile ? symbolInPattern(ctx.pattern) : "";
  const verdict = classifyGrep({ ...ctx, prefixes: job.repo.prefixes, symbol });
  if (verdict.reason !== "hit") return verdict;
  // A grep of a file and its header names both: each must be unchanged.
  const files = ctx.files || [ctx.rel];
  if (files.some((f) => f == null)) return { reason: "not_indexed" };
  for (const f of files) {
    const local = await localReason(job, f);
    if (local) return { reason: local, path: f };
  }
  if (job.answers.some((r) => r.kind === "grep" && r.sym === symbol)) return REPEAT_ALLOWED;
  const key = `sym:${symbol}`;
  const counts = readCapCounts(job.sessionId);
  if (capBudgetSpent(counts, key, SYMBOL_GREP_DENIALS_PER_SYMBOL)) return { reason: "symbol_grep_spent" };
  if (compound) return COMPOUND_COMMAND;
  const { repo } = job;
  const timeoutMs = lookupMs(job);
  if (!repo.namespace || !timeoutMs) return INDEX_UNANSWERED;
  if (!writeCapCounts(job.sessionId, spendCapBudget(counts, key))) return BUDGET_UNRECORDED;
  const result = await postBounded(
    "code.symbol",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      name: symbol,
      include_body: false,
      include_history: false,
      include_examples: false,
      include_lessons: false,
      lead: false,
    },
    { timeoutMs },
  );
  const definition = soleDefinition(result);
  if (!definition) return INDEX_UNANSWERED;
  // The answer names the definition's lines: its file must be unchanged too,
  // and the lines must be the indexed commit's.
  const defPath = String(definition.path);
  const defLocal = await localReason(job, defPath);
  if (defLocal) return { reason: defLocal, path: defPath };
  const defined = await definedAtIndexedCommit(job, definition);
  if (defined == null) writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), key, -1));
  if (!defined) return INDEX_UNANSWERED;
  const answer = symbolAnswer({
    pattern: ctx.pattern,
    symbol,
    definition,
    sha: repo.asOf,
    namespace: repo.namespace,
    mcpTool: job.mcpTool,
  });
  const text = refusalText({ sha: repo.asOf, tool: word, path: files.join(", "), answer });
  return { reason: "hit", text, answer: { kind: "grep", path: defPath, sym: symbol } };
}

/** The Read tool. A path outside the checkout is not judged. */
async function readItem(job, call) {
  const abs = path.resolve(call.cwd, call.read.path);
  const rel = pathUnder(job.repo.root, abs);
  if (rel == null) return null;
  return readShapedItem(job, {
    tool: call.tool,
    word: call.tool,
    rel,
    abs,
    offset: call.read.offset,
    limit: call.read.limit,
  });
}

/** The Grep tool. A missing search root is not judged: the grep fails itself. */
async function grepItem(job, call) {
  const { grep } = call;
  const abs = path.resolve(call.cwd, String(grep.path || "."));
  const rel = pathUnder(job.repo.root, abs);
  const isFile = isFileAt(abs);
  if (isFile == null) return null;
  // Grep output size is unknowable up front: tokens 0 either way.
  const item = (verdict) => decided(call.tool, verdict, { tokens: 0, path: verdict.path ?? (rel || "") });
  if (job.off) return item(SHUNT_OFF);
  // Claude Code's Grep lists matching files unless asked for the lines. A
  // one-file grep that asks for line numbers or context wants the lines:
  // as a file list it answers with the file's own name and costs a turn.
  if (isFile && rel != null && grep.wants_lines) {
    return { ...item({ reason: "file_grep_lines" }), input: { ...grep.input, output_mode: "content" } };
  }
  if (job.repeat) return item(REPEAT_ALLOWED);
  const outputMode = String(grep.output_mode || "files_with_matches");
  return item(await grepVerdict(job, { rel, isFile, pattern: grep.pattern, outputMode }, { word: call.tool }));
}

/** Each read or search segment of a `;` / `&&` / `|` chain, in order; only a
 *  command that is one read or one grep can be refused. */
async function shellItems(job, call, bulks) {
  const compound = isCompoundCommand(call.shell.command);
  const items = [];
  for (const bulk of bulks) {
    items.push(await bulkItem(job, { bulk, cwd: path.resolve(call.shell.cwd, bulk.cwd || "."), compound }));
  }
  return items;
}

/** One read- or search-shaped shell segment. Inside a `compound` command it
 *  passes: no lookup is made and no denial budget is spent. */
async function bulkItem(job, { bulk, cwd, compound }) {
  const root = job.repo.root;
  if (bulk.kind === "read") {
    const abs = path.resolve(cwd, bulk.file);
    const rel = pathUnder(root, abs);
    if (rel == null) return null;
    // A `sed -n 'A,Bp'` / `head -n N` / `tail -n +A` /
    // `awk 'NR>=A && NR<=B'` slice carries its span, so the read-window
    // cap judges it exactly as Read(offset, limit); `tail -n N` carries a
    // length alone, counted back from the file's last line; a whole-file
    // `cat`, `nl`, `tac`, `sed -n p` keeps the whole-file rule.
    const word = bulk.cmd || "cat";
    return readShapedItem(job, {
      tool: `Bash:${word}`,
      word,
      rel,
      abs,
      compound,
      offset: bulk.offset,
      limit: bulk.limit,
      fromEnd: bulk.offset == null && bulk.limit != null,
    });
  }
  const abs = path.resolve(cwd, bulk.dir);
  const rel = pathUnder(root, abs);
  const isFile = isFileAt(abs);
  if (isFile == null) return null;
  // The event names the search's own program, `git grep` as `git-grep` (TOOL_RE).
  const word = bulk.cmd === "git" ? "git grep" : bulk.cmd || "grep";
  const tool = `Bash:${word.replace(" ", "-")}`;
  const item = (verdict) => decided(tool, verdict, { tokens: 0, path: verdict.path ?? (rel || "") });
  if (job.off) return item(SHUNT_OFF);
  if (job.repeat) return item(REPEAT_ALLOWED);
  const files = (bulk.files || [bulk.dir]).map((f) => pathUnder(root, path.resolve(cwd, f)));
  return item(await grepVerdict(job, { rel, isFile, pattern: bulk.pattern, files }, { compound, word }));
}
