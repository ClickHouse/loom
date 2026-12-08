#!/usr/bin/env node
// loom-prompt-pack — UserPromptSubmit. LOOM_PROMPT_PACK, else the install
// option `prompt_pack`, says `auto`, `on` or `off`, and LOOM_PROMPT_CONTEXT=off
// (the option `prompt_context`) keeps it off. `auto`, when nothing is set:
// the prompt is searched only in the index of the checkout's own repository,
// the one at its `origin` remote, on the server and with the token this
// session uses (lib/repo-scope.mjs: the entry SessionStart writes, and the
// hooks around a read, a search or an edit renew once it has lapsed). An
// index matched through `upstream`, another remote, a fork's parent or the
// configured `code_repo`, and one whose name matches on another host, is
// another repository's: the prompt is not sent to it. Where no lookup has
// answered in the last ten minutes the hook asks itself (`code.repos`, which
// names the checkout's remotes and no prompt text). `on`: the prompt is searched in
// whatever index the lookup matched to the checkout. `off`: no request.
//
// Select one bounded lookup for a qualifying indexed-code question: symbol,
// callers or impact for a clear named target, otherwise search. Self-contained
// and local-only tasks skip it. Render the actual evidence without a cross-turn
// cache; later prompts may follow working-tree or index changes. Each unit of
// a search answer is held to the place test on its own (`places` in
// lib/prompt-pack.mjs). In Python, C and C++, TypeScript and JavaScript, Go,
// Rust and Java source a definition passes, and leading comments, imports
// and module-level code do not; a unit of any other file passes whatever its
// kind. Module-level code passes as the first result of an answer the pick
// model worded `high` or `medium` (below): the model read the prompt against
// its candidates and put that unit first. A test or a file of a test data
// directory passes when the prompt asks
// for tests or names its file, a document when the prompt asks for
// documentation or names its file, and a numbered Python migration, a C or
// C++ file in a directory below a directory named `external`, a top-level
// `extern` or `release` directory, a packaging script and the top-level
// `pyproject.toml` only when the prompt names the file. A class and its
// own methods send one pointer, a range over 200 lines gives way to a
// definition the answer holds inside it, and is otherwise sent as its first
// line and its length. An answer with no unit that passes sends nothing. The
// test does not say a pointer is where the fix is made: an answer that holds
// only other places is sent too.
//
// Below the pointers of a search answer goes one test line, when the first
// pointer sent whose definition the prompt names is a Python file with exactly one
// tracked test file named after it, in a checkout that configures pytest
// (`promptCheck` in lib/test-gate.mjs): that test's command, written the way
// the checkout runs pytest. It costs no request, a session gets a test once,
// and the test gate does not name it again at edit time. Otherwise nothing
// is said about tests, and nothing where LOOM_TEST_GATE says off or block:
// the line is the test gate's.
//
// Below those goes one test cost line, for a bug report (as the next paragraph
// reads one) in a session that has the test report (LOOM_TEST_REPORT=off
// stops the line), where the memory plane runs and an earlier session stored
// what a whole run of a slow test file costs in this repository
// (lib/test-cost.mjs): the file, its case count and seconds, the seconds of a
// run filtered with -k, to check a change with -k selections, and the shell
// call timeout a whole run needs where that is over the default. The row is
// read by its key, beside the search and inside the prompt's bound, unless
// the session keeps it: it keeps the row it read last, with the checkout it
// was read in. The line is sent only when that read has answered by the
// time the search has: under the launcher the read never holds the pointers
// back. The git calls that resolve the checkout's scope for it can.
// Where no script of the prompt has resolved the scope in the process, they
// run in this thread before the read is sent, each bounded at 1,500 ms (one
// `git config` where the index's match is cached), and the search's answer is
// taken after them. A script started on its own prints the pointers and then
// stays until the read has settled or the exit grace has passed. A row whose
// file the checkout does not hold prints nothing.
//
// Below that go at most two command conventions lines, for a bug report in a
// Claude Code session on a POSIX host, with or without the test report, where
// the memory plane runs (LOOM_TEST_REPORT=off stops them too): for each flag
// that three or more earlier sessions in the repository added to a command of
// a program they had already run, the sessions that did, the ones that had it
// on their first run of the program and the ones that ran the program
// (lib/command-flags.mjs). Its row is a second read by key, sent and waited
// for as the test cost row's is. The lines of both rows are the repository's
// own: a bug report whose search sends no pointers carries them alone.
//
// A search whose query reads as a bug report (twelve words or more, or a word
// such as `error` or `crash`) asks the server's pick model
// (LOOM_CODE_SEARCH_PICK_MODEL) to choose the pointers. It carries what is left
// of the prompt's bound, less 300 ms and 60,000 ms at most, as the server's
// deadline, so a pick that would run late is skipped or cut and the ranking
// comes back without it. The model says one word, which decides what is sent
// (`pointerBlock` in lib/prompt-pack.mjs). `high` or `medium`: the answer opens
// with its picks, and at most 3 pointers are sent from its top where the index
// labels it low-risk or it meets a set LOOM_PROMPT_PACK_MIN_CONF, the first pick
// alone where only the word admits it (the reply marks no other unit as a
// pick), and none when the first is no place to edit. `low`:
// none. No word (no pick model, a pick skipped, cut or failed, a pick call the
// server's inference gateway refused for the caller): the answer as any other
// prompt's. Under the pointers of a `high` answer goes the server's one sentence
// on the cause, when it wrote one, labelled as a candidate a model wrote and
// nothing checked: a second call of the pick model, inside the same bound.
//
//   LOOM_PROMPT_PACK=auto|on|off    as above; unset, auto
//   LOOM_PROMPT_PACK_MIN_CONF=0.7   skip below this retrieval_confidence; unset, skip
//                                   unless the index labels its answer low-risk (from
//                                   0.7 by default) or the pick model worded it high
//                                   or medium. A search with no semantic leg reads
//                                   0.5: 0.5 or lower sends its pointers too
//   LOOM_PROMPT_PACK_TOP_K=3        pointers per prompt
//   LOOM_PROMPT_PACK_TIMEOUT_MS=2500 the bound of a prompt that asks for no pick (one
//                                   that does not read as a bug report, and a named
//                                   question whatever it reads as): the repository
//                                   lookup, the answer and the test line share it
//   LOOM_PROMPT_PACK_PICK_TIMEOUT_MS=6000 that bound for a searched prompt that reads as
//                                   a bug report, in place of the one above and on every
//                                   server. The server starts a pick only with 2,600 ms
//                                   of its deadline left: under about 2,900 ms plus what
//                                   the lookup and the search take, no pick is made
// A prompt waits no longer than its bound where the repository lookup is cached. A
// lookup that is asked gives each of its requests 500 ms at least, whatever is left of
// the bound (MIN_STATUS_MS in lib/repo-scope.mjs), so on a slow server the hook ends
// later: 500 ms past the bound when the listing used it up and the index's status is
// still asked for, and 1,500 ms past it at most (7,500 ms for a bug report, 4,000 ms
// for another prompt), when the lookup waited the whole bound for another process's
// lookup of the checkout and then made its own three requests. No search is sent after
// a lookup that used the bound up.
// Under Claude Code the launcher (loom-record) stops waiting for this hook's answer
// after twice the request bound plus nine seconds, 15,000 ms at that bound's floor:
// neither bound holds past that, and a pick still running then is no answer.

import {
  envNumber,
  gateAdvises,
  gitToplevel,
  planeEnabled,
  postBounded,
  promptPointersMode,
  readStdinJson,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { CACHE_TTL_MS, lastLookup, lookupIndexedRepo, ownIndexed, resolveIndexedRepo } from "../lib/repo-scope.mjs";
import {
  checkPointer,
  codeLookup,
  lookupBody,
  packPayload,
  pickAsked,
  pickDeadline,
  pointerBlock,
  renderPack,
} from "../lib/prompt-pack.mjs";
import { symbolAnswerText } from "../lib/code-shunt.mjs";
import { renderBlast } from "../lib/blast-radius.mjs";
import { recalledDataBlock } from "../lib/prompt-recall.mjs";

// `auto`, `on` or `off`; off too in a mode without the code plane.
const POINTERS = planeEnabled("code") ? promptPointersMode() : "off";
// The user's prompt waits on this lookup; pointers that arrive later help no one. The
// bound of a prompt that asks for no pick: its repository lookup, answer and test line.
const TIMEOUT_MS = Math.round(envNumber("LOOM_PROMPT_PACK_TIMEOUT_MS", 2500, { min: 200 }));
// Unset, the gate is the index's own low-risk label, which a picked answer is not held to.
const MIN_CONF = envNumber("LOOM_PROMPT_PACK_MIN_CONF", null, { min: 0, max: 1 });
const TOP_K = Math.round(envNumber("LOOM_PROMPT_PACK_TOP_K", 3, { min: 1, max: 5 }));
// A prompt the listwise pick is asked for waits for the server's model call: its bound
// in place of the one above, from the repository lookup on and on a server with no pick
// model too.
const PICK_TIMEOUT_MS = Math.round(envNumber("LOOM_PROMPT_PACK_PICK_TIMEOUT_MS", 6000, { min: 200 }));
// The test line is the test gate's: sent in the modes that name a test at edit time.
const TEST_LINE = gateAdvises();
// The test cost line and the command conventions lines are read from memory,
// only where that plane runs: the library of each and its function that reads
// the row. The test report's switch is read with each line, in the library a
// bug report loads.
const ROW_LINES = planeEnabled("memory")
  ? [
      ["../lib/test-cost.mjs", "costLine"],
      ["../lib/command-flags.mjs", "flagsLine"],
    ]
  : [];

const CONSUMER = "claude-code-prompt-pack";
// The lookups a session makes as it starts: SessionStart's, and the MCP headers helper's.
const START_LOOKUPS = new Set(["claude-code-session-start", "claude-code-mcp-headers"]);

/** The index the prompt is searched in: the resolver every hook shares
 *  (lib/repo-scope.mjs — its cache, its candidates), which names the
 *  checkout's remotes to the server and nothing of the prompt.
 *
 *  `on`: whatever index that resolver matched to the checkout.
 *
 *  `auto`: only the index of the checkout's own repository (`ownIndexed`).
 *  The last lookup's answer stands for ten minutes, whatever it says and
 *  also when the server gave none: within them the hook asks nothing where
 *  the answer is not that index. A server that is away, or one that refuses
 *  the lookup, so costs the prompts of that time no second bound. The hook
 *  asks itself where there is no such answer, and once where the lookup the
 *  session made as it started went unanswered, so the one prompt of a
 *  headless run is not left without pointers. A lookup that fails leaves the
 *  prompt unsent. `timeoutMs` is the prompt's bound. */
async function indexedRepo(root, timeoutMs) {
  const lookup = { consumer: CONSUMER, timeoutMs };
  if (POINTERS === "on") return resolveIndexedRepo(root, lookup);
  const last = lastLookup(root);
  const stands = last && Date.now() - last.ts < CACHE_TTL_MS && !(last.unresolved && START_LOOKUPS.has(last.by));
  const entry = stands ? last : (await lookupIndexedRepo(root, lookup)).entry;
  return ownIndexed(entry) ? entry : { indexed: false };
}

function requestLookup(op, body, options) {
  if (op === "code.symbol") return postBounded("code.symbol", body, options);
  if (op === "code.callers") return postBounded("code.callers", body, options);
  if (op === "code.impact") return postBounded("code.impact", body, options);
  return postBounded("code.search", body, options);
}

function renderLookup(lookup, body, response, repo) {
  if (!response || response.abstain || response.ambiguous) return "";
  if (lookup.op === "code.symbol") {
    const text = symbolAnswerText(response, { asOf: repo.asOf, namespace: repo.namespace });
    const definition = response.definitions?.[0];
    const signature = definition?.signature;
    const answer = text && signature ? `${text} Signature: ${String(signature).slice(0, 160)}` : text;
    if (!answer || !lookup.includeBody || response.definitions.length !== 1 || definition.elided || !definition.body)
      return answer;
    return `${answer}\n${recalledDataBlock(definition.body)}`;
  }
  if (lookup.op === "code.impact") return renderBlast(lookup.name, response, { maxNames: TOP_K });
  const results = (response.edges || [])
    .filter((e) => e.path && e.line && e.from_symbol)
    .map((e) => ({
      path: e.path,
      start_line: e.line,
      symbol: `${e.from_symbol} --${e.edge_kind || "unspecified"}--> ${e.to_symbol || "target not returned"}`,
    }));
  const precision =
    response.epistemic === "exact"
      ? "exact for returned indexed relationships"
      : `counts are floors (${(response.causes || []).join(", ") || "indexed code only"})`;
  const bounded = response.truncated ? "; response truncated" : "";
  return renderPack(
    { results },
    {
      cap: TOP_K,
      header: `Loom code.callers returned indexed relationships (showing at most ${TOP_K}); ${precision}${bounded}:`,
    },
  ).text;
}

/** The test line for the pointers of a search answer that were sent, or "":
 *  for the file `checkPointer` reads from them, inside what is left of the
 *  prompt's bound, which ends at `until`. It loads the test gate's library only
 *  for a prompt that has such a file (a bug report's cost line loads it too:
 *  `rowNote`), and the test is noted so the gate does not name it again. */
async function testLine(pointers, prompt, root, payload, until) {
  const rel = checkPointer(pointers, prompt);
  const left = until - Date.now();
  if (!rel || left <= 0) return "";
  const { promptCheck, remember } = await import("../lib/test-gate.mjs");
  const check = promptCheck(root, rel, prompt, { sessionId: payload.session_id, timeoutMs: Math.min(left, 2000) });
  if (!check) return "";
  remember(payload.session_id, "named", [check.test]);
  return check.text;
}

/** The line of one row of the session's repository, or "": the test cost
 *  line (`costLine` in lib/test-cost.mjs) or the command conventions lines
 *  (`flagsLine` in lib/command-flags.mjs). The library is loaded only for a
 *  bug report, with the test gate's and the test report's libraries it
 *  imports, whether or not the session has a test report. Never rejects.
 *  `main` does not wait for it when the search answers first, and neither
 *  does the launcher, which exits with the answer; a script started on its
 *  own stays until the read has settled or the exit grace has passed
 *  (`scheduleExit`). `scopeOf` resolves the checkout's scope once for both. */
function rowNote([library, line], payload, root, scopeOf, options) {
  return import(library).then((lib) => lib[line](payload.session_id, root, scopeOf, options)).catch(() => "");
}

async function main() {
  if (POINTERS === "off") {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const payload = await readStdinJson();
  const started = Date.now();
  const prompt = String(payload.prompt || "");
  const lookup = codeLookup(prompt, token);
  if (!lookup) {
    scheduleExit(0);
    return;
  }
  // One bound for the pointers, chosen before any request: the repository lookup, the
  // answer and the test line share it.
  const pick = pickAsked(lookup, token);
  const bound = pick ? PICK_TIMEOUT_MS : TIMEOUT_MS;
  const until = started + bound;

  const cwd = payload.cwd || process.cwd();
  const root = gitToplevel(cwd);
  if (!root) {
    scheduleExit(0);
    return;
  }
  const repo = await indexedRepo(root, bound);
  if (!repo.indexed) {
    scheduleExit(0);
    return;
  }

  const body = lookupBody(repo, lookup, { topK: TOP_K, token });
  const left = until - Date.now();
  // The repository lookup used the bound up: the prompt goes on without pointers.
  if (!body || left <= 0) {
    scheduleExit(0);
    return;
  }
  // The server skips a pick it cannot finish by the deadline, cuts one that runs past it,
  // and answers with the ranking it has: without a deadline a late pick is no answer at all.
  if (pick) body.deadline_ms = pickDeadline(left);
  const options = { token, serverUrl: resolveServerUrl(), timeoutMs: left };
  const asked = requestLookup(lookup.op, body, options);
  // Started beside the search, once that is sent, and not waited for after it.
  let scope = null;
  const scopeOf = () => (scope ??= resolveScope(cwd));
  const rows = pick && payload.session_id ? ROW_LINES : [];
  const lines = rows.map((row) => rowNote(row, payload, root, scopeOf, options));
  const res = await asked;
  // A search answer sends its places to edit, and the test line reads the same ones.
  const sent =
    lookup.op === "code.search" ? pointerBlock(body, res, prompt, { topK: TOP_K, minConfidence: MIN_CONF }) : null;
  const text = sent ? sent.text : renderLookup(lookup, body, res, repo);
  const check = TEST_LINE && text && sent ? await testLine(sent.pointers, prompt, root, payload, until) : "";
  // What each read has answered by now, or nothing: a settled promise wins the race.
  // A row's line is the repository's own: it goes with or without pointers.
  const notes = await Promise.all(lines.map((line) => Promise.race([line, Promise.resolve("")])));
  scheduleExit(0);
  const context = [text, check, ...notes].filter(Boolean).join("\n");
  return context ? packPayload(context) : undefined;
}

runHookMain(main);
