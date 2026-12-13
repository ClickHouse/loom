#!/usr/bin/env node
// loom-file-context — PostToolUse (Read|Grep|Bash), PreToolUse
// (Edit|Write|MultiEdit|NotebookEdit) and PreCompact.
//
// When the agent first reads a file locally, and before it edits one it has
// not read, ask Loom what it knows about THAT file (`memory.for_file`:
// memories whose files[] facet names it) and hand the rendered block to the
// model as additionalContext: on the read's result, or before the edit.
// A constraint that arrives after the edit is a review comment; before the
// edit it is a constraint. The agent does not have to remember to search.
//
// Posture matches the other hooks: fail-open, bounded requests, never a
// permission decision — this hook only ADDS context, and costs no model
// request. The same request reads the repository's primary code namespace
// (team file rules and design decisions, marked "Team rule (by …)" or
// "Decision (by …)") when the checkout's cached repo entry names one (a
// fresh cache: the primer and the shunt write it, and a read or an edit
// renews one that has lapsed).
//
// One lookup per session, agent context and file. Seen files are kept in
// $TMPDIR (sessionStatePath "file-context") by their path on disk, keyed
// under the subagent's id for a call a subagent made, and forgotten at
// PreCompact, since a compaction drops the blocks from the context. Two hooks
// of one turn that read the same file ask once: the lookup is claimed
// (claimLookup), and the hook that does not get it adds nothing. A hook gives
// its claim back when its lookup is over, when the launcher stops waiting for
// its answer, and when its process exits (releaseOnce); only one the host ends
// leaves a claim, which holds off the file's lookups for CLAIM_STALE_MS.
//
// A record is handed once: the state also keeps what the agent context was
// handed, a record whole with a prompt (loom-prompt-recall, the main thread's)
// and each line of a file's block, and forgets them at PreCompact too. The
// server names the rows a block prints, each with its line, and a row the
// context holds is taken out after the answers, in the call's order: a record
// linked to two files is printed under the first where it reads the same under
// both, and a block with no new row is not sent. A row's line is its file's:
// a record whose code changed in the second file is printed there with that
// state. A row the server marks binding (a team row, a decision, a constraint)
// is printed under every file it names, since a block's header is what says
// the rule holds for that file. A server that names no rows gets its block
// sent as it is.
//   - After a read (Read, a Grep of one file, a shell read or one-file grep of
//     files in the checkout): a file seen is not asked about again. At most
//     READ_FILES_PER_CALL files per call, asked side by side under one
//     READ_LOOKUP_TIMEOUT_MS bound, and READ_LOOKUPS_PER_SESSION lookups per
//     session; READ_UNANSWERED_PER_SESSION lookups the server did not answer
//     end them for the session. An unanswered file stays unseen.
//   - An empty answer counts as the file's answer, except while the checkout's
//     last repository lookup is one the server did not answer: the request
//     then lacks the id of a fork's parent that only the server names, so the
//     file stays unseen and its next read or edit asks again.
//   - Before an edit: a file seen within LOOM_FILE_CONTEXT_TTL_MIN (default
//     30) is not asked about again, so the tenth edit costs nothing and a
//     rule written mid-session still arrives; the request has the hooks'
//     bound. A lookup the server did not answer holds off the file's next
//     edit lookup for as long, and leaves the file unseen for a read. A
//     line or a whole record handed within the same window is not printed
//     again; one handed longer ago is, with its file's block.
//
//   LOOM_FILE_CONTEXT=off             disable
//   LOOM_FILE_CONTEXT_TOKENS=300      budget for the block's rows other than decisions
//                                     and constraints, which the server prints whole
//   LOOM_FILE_CONTEXT_TTL_MIN=30      before an edit, re-inject for the same file after this

import fs from "node:fs";
import path from "node:path";
import {
  gitToplevel,
  pathUnder,
  planeEnabled,
  postBounded,
  readStdinJson,
  realPath,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  envSwitch,
} from "../lib/loom-client.mjs";
import {
  FILE_CONTEXT_STATE as STATE,
  READ_FILES_PER_CALL,
  READ_LOOKUP_TIMEOUT_MS,
  checkoutRepoIds,
  claimLookup,
  contextPayload,
  decideInject,
  heldLine,
  holdsRecord,
  lookupFileContext,
  readContextPayload,
  readLookupsLeft,
  readPaths,
  relativeForLookup,
  releaseLookup,
  repoLookupUnanswered,
  runLabelHeaders,
  seenKey,
  targetPath,
  teamRulesNamespace,
  withHeld,
  withoutHeld,
} from "../lib/file-context.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { noRecallNow, offView } from "../lib/session-switches.mjs";
import { readSessionState, writeSessionState } from "../lib/tmp-state.mjs";

const EVENT = process.argv[2] || "";
const ENABLED = planeEnabled("memory") && envSwitch("LOOM_FILE_CONTEXT", true);
const CODE = planeEnabled("code");
const TOKENS = Number(process.env.LOOM_FILE_CONTEXT_TOKENS || 300);
const TTL_MS = Number(process.env.LOOM_FILE_CONTEXT_TTL_MIN || 30) * 60 * 1000;
// A read's result is held for its lookups: stdin, git, the renewal of a
// lapsed repository entry and the request each have a bound of their own,
// which together can pass this. Started as a hook of its own, the script ends
// its process by this whatever hangs; in the launcher its answer is waited
// for no longer (its row in WAITED, loom-record.mjs).
const READ_EXIT_MS = 2 * READ_LOOKUP_TIMEOUT_MS;

/** Mark `keys` seen and `records` (unheld's) held, and add to the session's counts, on
 *  the state as it is now: another hook of the session may have written it
 *  during the lookup. */
function remember(sessionId, keys, { reads = 0, unanswered = 0, records = [] } = {}) {
  let state = readSessionState(STATE, sessionId);
  const now = Date.now();
  for (const key of keys) state = decideInject(state, key, now, 0).cache;
  if (records.length) state = withHeld(state, records, now);
  if (reads) {
    state.reads = Number(state.reads || 0) + reads;
    state.unanswered = Number(state.unanswered || 0) + unanswered;
  }
  writeSessionState(STATE, sessionId, state);
}

/** The keys of `keys` whose lookup this hook takes (claimLookup), still
 *  unseen within `ttlMs` on the state as it is once they are taken: another
 *  hook of the turn may have asked about a file since this one read the
 *  state. The caller releases what it gets. */
function takeLookups(sessionId, keys, ttlMs) {
  const taken = keys.filter((key) => claimLookup(sessionId, key));
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  return taken.filter((key) => {
    if (decideInject(state, key, now, ttlMs).inject) return true;
    releaseLookup(sessionId, key);
    return false;
  });
}

/** Give the lookups of `keys` back, once: when they are over (the caller's
 *  `finally`), when the launcher stops waiting for the answer (`wait`: the
 *  session is not shown it), or when the process exits first, which runs no
 *  `finally`. A claim left behind holds off the file's lookups (CLAIM_STALE_MS). */
function releaseOnce(sessionId, keys, wait) {
  let claimed = true;
  const release = () => {
    if (!claimed) return;
    claimed = false;
    for (const key of keys) releaseLookup(sessionId, key);
  };
  process.once("exit", release);
  wait?.addEventListener("abort", release, { once: true });
  return release;
}

/** What `answers` (lookupFileContext's, in the call's order) add for the agent
 *  context `agentId`: each one's text without the rows the context holds, ""
 *  for one with nothing new, and what the lines they hand are held under
 *  (heldLine). A row is held when the state as it is now says so within
 *  `ttlMs`, of its record whole or of this line of it, or an earlier answer of
 *  the call prints the line. A binding row is never held. */
function unheld(sessionId, agentId, answers, ttlMs) {
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  const handed = new Set();
  const record = (row) => seenKey(agentId, row.id);
  const line = (row) => heldLine(record(row), row.line);
  const held = (row) =>
    !row.binding &&
    (handed.has(line(row)) || holdsRecord(state, record(row), now, ttlMs) || holdsRecord(state, line(row), now, ttlMs));
  const blocks = answers.map((answer) => {
    const block = withoutHeld(answer, held);
    for (const row of block.rows) if (!row.binding) handed.add(line(row));
    return block.rendered;
  });
  return { blocks, records: [...handed] };
}

function isFile(abs) {
  try {
    return fs.statSync(abs).isFile();
  } catch {
    return false;
  }
}

/** `abs` as the file system names it, a symlink to a file under its own name:
 *  in a checkout it is a path of its own, as pathUnder reads it, and its
 *  target is another file. */
function diskPath(abs) {
  let link = false;
  try {
    link = fs.lstatSync(abs).isSymbolicLink();
  } catch {
    // A path that does not exist yet (a Write's new file) is no link.
  }
  return link ? path.join(realPath(path.dirname(abs)), path.basename(abs)) : realPath(abs);
}

/** Renew the checkout's repository entry when it has lapsed, where the mode
 *  runs the code index it comes from. Under Claude Code only a shell read,
 *  search or issue search the code hook judges looks the checkout up before a
 *  shell command, so a session that works through other shell commands lets
 *  the shared entry lapse, and with it the team namespace of this request. The lookup has READ_LOOKUP_TIMEOUT_MS for its first request and
 *  what is left of it, half a second at least, for its second, ahead of the
 *  request's own bound: a read whose lookup and request together pass
 *  READ_EXIT_MS leaves its file unseen, and the next read asks with the
 *  renewed entry. */
async function renewRepoEntry(root) {
  if (!CODE || !root || readCache(root)) return;
  await resolveIndexedRepo(root, { consumer: "claude-code-file-context", timeoutMs: READ_LOOKUP_TIMEOUT_MS });
}

/** After a read: the block of each file of the checkout the call read that
 *  this agent context has not been shown, as the hook's answer, without the
 *  records the context holds. A call that read only seen files costs no git
 *  call and no request. `wait` is the launcher's signal, aborted once it no
 *  longer waits for the answer. */
async function afterRead(payload, token, wait) {
  scheduleExit(0, READ_EXIT_MS);
  const cwd = payload.cwd || process.cwd();
  const sessionId = payload.session_id;
  const key = (abs) => seenKey(payload.agent_id, abs);
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  // A directory or a missing path has no memory to look up.
  const fresh = [...new Set(readPaths(payload.tool_name, payload.tool_input, cwd).filter(isFile).map(diskPath))].filter(
    (abs) => decideInject(state, key(abs), now, Infinity).inject,
  );
  const left = Math.min(READ_FILES_PER_CALL, readLookupsLeft(state));
  const root = fresh.length && left ? gitToplevel(cwd) : "";
  if (!root) return;
  // Nor has a file outside the checkout.
  const inCheckout = fresh
    .map((abs) => ({ abs, rel: pathUnder(root, abs) }))
    .filter((f) => f.rel)
    .slice(0, left);
  const taken = new Set(
    takeLookups(
      sessionId,
      inCheckout.map((f) => key(f.abs)),
      Infinity,
    ),
  );
  const unseen = inCheckout.filter((f) => taken.has(key(f.abs)));
  if (!unseen.length) return;
  const release = releaseOnce(
    sessionId,
    unseen.map((f) => key(f.abs)),
    wait,
  );

  try {
    const scope = resolveScope(cwd);
    await renewRepoEntry(root);
    // An empty answer is also an answer for this session, unless the request
    // may have lacked a repository id (repoLookupUnanswered). Read where the
    // request's ids are: another hook's repository lookup can be answered while
    // this request waits, and the entry it writes says nothing about this request.
    const emptyCounts = !repoLookupUnanswered(root);
    const entry = readCache(root);
    const repoIds = checkoutRepoIds(scope, cwd);
    const bound = {
      token,
      serverUrl: resolveServerUrl(),
      timeoutMs: READ_LOOKUP_TIMEOUT_MS,
      headers: runLabelHeaders(sessionId),
    };
    const answers = await Promise.all(
      unseen.map(({ rel }) =>
        lookupFileContext({ scope, rel, tokenBudget: TOKENS, entry, repoIds, post: postBounded, bound }),
      ),
    );
    // An unanswered file stays unseen: its next read, or its edit, asks again.
    // So does every file of an answer the launcher no longer waits for: the
    // session is not shown it.
    const answered = wait?.aborted
      ? []
      : unseen
          .map((f, i) => ({ ...f, answer: answers[i] }))
          .filter((f) => f.answer && (f.answer.rendered || emptyCounts));
    const withMemory = answered.filter((f) => f.answer.rendered);
    const teamNamespace = teamRulesNamespace(entry, scope);
    const { blocks, records } = unheld(
      sessionId,
      payload.agent_id,
      withMemory.map((f) => f.answer),
      Infinity,
    );
    remember(
      sessionId,
      answered.map((f) => key(f.abs)),
      { reads: unseen.length, unanswered: answers.filter((a) => a === null).length, records },
    );
    const found = withMemory
      .map(({ rel }, i) => ({ rel, rendered: blocks[i], teamNamespace }))
      .filter((f) => f.rendered);
    return found.length ? readContextPayload(found) : undefined;
  } finally {
    release();
  }
}

/** Before an edit: the target file's block as the hook's answer, without the
 *  lines and whole records this agent context was handed within the TTL,
 *  unless the context was shown the file within it. */
async function beforeEdit(payload, token) {
  const file = targetPath(payload.tool_name, payload.tool_input);
  if (!file) return;
  const cwd = payload.cwd || process.cwd();
  const sessionId = payload.session_id;
  const key = seenKey(payload.agent_id, diskPath(path.resolve(cwd, file)));
  // An edit lookup the server did not answer is kept under its own key: it
  // holds off the file's next edit lookup, and the file stays unseen for a read.
  const unanswered = `unanswered-edit\n${key}`;
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  if (!decideInject(state, key, now, TTL_MS).inject || !decideInject(state, unanswered, now, TTL_MS).inject) return;
  if (!takeLookups(sessionId, [key], TTL_MS).length) return;
  const release = releaseOnce(sessionId, [key]);

  try {
    const root = gitToplevel(cwd);
    const rel = relativeForLookup(root, file, cwd);
    const scope = resolveScope(cwd);
    await renewRepoEntry(root);
    // Read where the request's ids are, not after the answer (as in afterRead).
    const emptyCounts = !repoLookupUnanswered(root);
    // The checkout's cached repo entry names the repository's primary code
    // namespace; its team file rules ride the same one request.
    const entry = root ? readCache(root) : null;
    const answer = await lookupFileContext({
      scope,
      rel,
      tokenBudget: TOKENS,
      entry,
      repoIds: checkoutRepoIds(scope, cwd),
      post: postBounded,
      bound: { token, serverUrl: resolveServerUrl(), headers: runLabelHeaders(sessionId) },
    });
    if (answer === null) {
      remember(sessionId, [unanswered]);
      return;
    }
    const teamNamespace = teamRulesNamespace(entry, scope);
    const { blocks, records } = unheld(sessionId, payload.agent_id, [answer], TTL_MS);
    // An empty answer is also an answer for this session, unless the request
    // may have lacked a repository id: the file's next edit or read asks again.
    if (answer.rendered || emptyCounts) remember(sessionId, [key], { records });
    return blocks[0] ? contextPayload(blocks[0], { rel, teamNamespace }) : undefined;
  } finally {
    release();
  }
}

async function answer(wait) {
  if (!ENABLED) return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  const payload = await readStdinJson();
  // Off the record, or a tool call of a `loom: no-recall` prompt: no lookup.
  const view = offView(payload);
  if (view.off || (EVENT !== "PreCompact" && noRecallNow(payload, view, EVENT))) return undefined;
  if (EVENT === "PostToolUse") return afterRead(payload, token, wait);
  if (EVENT !== "PreCompact") return beforeEdit(payload, token);
  // The blocks and the prompt's records go with the compacted context: every
  // file is unseen again and no record is held. The session's lookup counts stay.
  const { held, ...state } = readSessionState(STATE, payload.session_id);
  if (held || Object.keys(state.seen || {}).length)
    writeSessionState(STATE, payload.session_id, { ...state, seen: {} });
  return undefined;
}

async function main(wait) {
  try {
    return await answer(wait);
  } finally {
    scheduleExit(0);
  }
}

runHookMain(main);
