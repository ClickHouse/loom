// What a whole run of a slow test file costs in this repository, told to a
// session before it chooses how to check a change. A session that does not
// know the cost runs the whole file where a selection of it answers in
// seconds.
//
// The number is in the result file the test report has pytest write
// (lib/test-report.mjs): its first testsuite holds the case count and the
// run's seconds. hooks/loom-test-report.mjs notes them for a command that is
// one pytest run of one test file (`noteCommand`), in the session's private
// state: for each file, the costliest whole run that passed and the runs
// filtered with -k. A run that outlives its shell call writes the file after
// that call's hook ran, so the launcher reads it once more before it removes
// the file at the session's end (`settleRun`).
//
// hooks/loom-prompt-pack.mjs reads the repository's one memory row by its key
// beside a bug report's search and prints one line under the pointers
// (`costLine`). At the session's end hooks/loom-session-memory.mjs hands the
// row to the flusher (`costPost`), where the session's runs say something
// the row it read does not (`revised`).
//
// What leaves the machine is the file's path in the checkout, a case count
// and seconds, under the repository's id. A path that holds a character
// outside letters, digits and `._/-`, is over 160 characters or is changed by
// the secret redaction is not sent.

import fs from "node:fs";
import path from "node:path";
import { gitToplevel, hookClient, pathUnder, postBounded, redactSecrets } from "./loom-client.mjs";
import { fileRun, mayRunTests } from "./test-gate.mjs";
import { newReport, runCost, seenReport } from "./test-report.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";

// A whole run shorter than this is not worth a line in a prompt.
const MIN_WHOLE_SECONDS = 60;
// The default timeout of one shell call under Claude Code.
const CALL_TIMEOUT_SECONDS = 120;
const MAX_PATH = 160;
// The files whose runs a session's state holds, and the filtered runs of each.
const MAX_FILES = 8;
const MAX_SAMPLES = 15;

// The session's runs: `{ pending, files }`, by each file's absolute path.
const RUNS = "test-cost";
// The repository's row as the session read it: `{ read, row }`.
const ROW = "test-cost-row";

const isFile = (file) => Boolean(fs.statSync(file, { throwIfNoEntry: false })?.isFile());

/** `file`, a path in the checkout, when it may be sent, else "". */
function sendable(file) {
  const p = String(file || "");
  const plain = p.length <= MAX_PATH && /^(?!\/)[\w./-]+\.py$/.test(p) && !p.split("/").includes("..");
  return plain && redactSecrets(p) === p ? p : "";
}

/** Two measures of one thing, in whole seconds, differ by more than a
 *  quarter of the stored one, and by more than their rounding. */
const apart = (seen, stored) => Math.abs(seen - stored) > Math.max(stored / 4, 2);

/** `run` (`fileRun`) with `file`, the absolute path of the file it names, or
 *  null where the command names none that is there. The payload's `cwd` is
 *  the session's folder before the command or after it, so the run's own
 *  `cd` is tried first and then left out. */
function located(run, cwd) {
  if (!run) return null;
  const file = [path.resolve(cwd, run.dir, run.path), path.resolve(cwd, run.path)].find(isFile);
  return file ? { ...run, file } : null;
}

/** Add what `run` cost to `state`, from the head of the report it wrote. A
 *  report whose first case is in another file is another run's (pytest names
 *  the file from its root, a folder at or above the file's). A whole run
 *  counts when no case failed: one that stopped at a failure took less. The
 *  file is put last, so the bound drops the one least recently run. */
function add(state, run, head) {
  const cost = runCost(head);
  if (!cost?.file || !run.file.split(path.sep).join("/").endsWith(`/${cost.file}`)) return;
  const { [run.file]: seen = {}, ...files } = state.files || {};
  const whole = run.whole && !cost.failed && cost.seconds > (seen.whole?.seconds ?? -1);
  const next = {
    ...seen,
    ...(whole ? { whole: { tests: cost.tests, seconds: cost.seconds } } : {}),
    ...(run.whole ? {} : { filtered: [...(seen.filtered || []), [cost.tests, cost.seconds]].slice(-MAX_SAMPLES) }),
  };
  if (next.whole || next.filtered) files[run.file] = next;
  state.files = Object.fromEntries(Object.entries(files).slice(-MAX_FILES));
}

/**
 * Note a shell command the test report was read for: its text, its visible
 * `output`, the `head` of the report when a run wrote it since the session's
 * last read (else null), and the payload's `cwd`.
 *
 * The report is the command's when the command is one pytest run of one test
 * file (`fileRun`) and its output shows pytest's summary with the seconds
 * the report holds: a run the option did not reach writes no report, and the
 * one read after it is an earlier run's. A run whose output shows no summary
 * has not ended: it is kept as the session's pending run. A report that
 * comes with a later command is the pending run's when that command starts
 * the same run again, or starts no test run at all (`mayRunTests`), as a
 * command that only names a runner does. Any other command drops the pending
 * run: a report after it could be either's.
 */
export function noteCommand(sessionId, { command, output, head, cwd }) {
  try {
    const run = located(fileRun(command, output), cwd || process.cwd());
    const state = readSessionState(RUNS, sessionId);
    const pending = state.pending;
    if (!run && !pending) return;
    if (!run && !mayRunTests(command)) {
      if (!head) return;
      add(state, pending, head);
      state.pending = undefined;
    } else {
      const open = Boolean(run && run.seconds === null);
      const again = Boolean(open && pending && pending.file === run.file && pending.whole === run.whole);
      // The summary's seconds and the report's are two clocks on one run.
      const ended = run && !open && Math.abs(run.seconds - runCost(head)?.seconds) <= Math.max(1, run.seconds / 20);
      if (head && (again || ended)) add(state, run, head);
      state.pending = open && (!pending || again) ? { file: run.file, whole: run.whole } : undefined;
    }
    writeSessionState(RUNS, sessionId, state);
  } catch {
    /* nothing noted */
  }
}

/** At the session's end, before its report is removed: a report written
 *  since the session's last read is the pending run's. One bounded read of
 *  the session's own file, and no token is read. */
export function settleRun(sessionId) {
  try {
    const state = readSessionState(RUNS, sessionId);
    if (!state.pending) return;
    const seen = seenReport(sessionId);
    const report = seen && newReport(sessionId, seen);
    if (report) add(state, state.pending, report.head);
    state.pending = undefined;
    writeSessionState(RUNS, sessionId, state);
  } catch {
    /* nothing noted */
  }
}

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim. It names the repository by the tag a session is told at its start,
 *  so recall in another repository of the namespace does not serve it as
 *  that repository's. */
export function claim(repo, { path: file, tests, seconds, filtered }) {
  const whole = `In the repository tagged repo:${repo}, a whole run of ${file} collects about ${tests} cases and takes about ${seconds} s`;
  return filtered ? `${whole}; a run of it filtered with -k takes about ${filtered} s.` : `${whole}.`;
}

const CLAIM =
  /^In the repository tagged repo:(\w+), a whole run of ([\w./-]+\.py) collects about (\d{1,9}) cases and takes about (\d{1,6}) s(?:; a run of it filtered with -k takes about (\d{1,6}) s)?\.$/;

/** What a row's value claims of the repository whose id is `repo`,
 *  `{ path, tests, seconds, filtered? }`; null for a value that is not
 *  `claim`'s text. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo || !sendable(found[2])) return null;
  const filtered = found[5] ? { filtered: Number(found[5]) } : {};
  return { path: found[2], tests: Number(found[3]), seconds: Number(found[4]), ...filtered };
}

/** The line a prompt carries. It is made of the claim's parts and never of
 *  the stored text, so a row written by another hand adds no sentence. */
export function renderCost({ path: file, tests, seconds, filtered }) {
  const slow =
    seconds > CALL_TIMEOUT_SECONDS ? `, longer than the default ${CALL_TIMEOUT_SECONDS} s timeout of a shell call` : "";
  return (
    `Test cost in this repository (measured in earlier sessions): a whole run of ${file} collects about ${tests} ` +
    `cases and takes about ${seconds} s${slow}.` +
    (filtered ? ` A run filtered with -k takes about ${filtered} s.` : "") +
    " Check a change with -k selections of the cases it affects."
  );
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`, the runner as the id. */
export const costKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/test-cost/pytest` : "");

/** The row's identity: under the agent that wrote the row, where the session
 *  read one. A read finds another agent's row, and a write names its own. */
const identity = (scope, agent) => ({
  org: scope.org,
  namespace: scope.namespace,
  agent: agent || scope.agent,
  memory_key: costKey(scope),
});

/**
 * The line for a prompt of a session that has the test report, in the
 * checkout at `root`, or "": the repository's row, read once a session
 * (`memory.get` by key, bounded by `options.timeoutMs`) and kept in the
 * session's state, a miss too, with the agent that wrote it. `scopeOf()` is
 * asked only for that read. An answer that does not come and an error give no
 * line, and a later prompt asks again. A row gives none whose value is not
 * `claim`'s text, whose whole run is under `MIN_WHOLE_SECONDS`, or whose
 * file the checkout does not hold.
 */
export async function costLine(sessionId, root, scopeOf, options) {
  try {
    if (!seenReport(sessionId)) return "";
    let held = readSessionState(ROW, sessionId);
    if (!held.read) {
      const scope = scopeOf();
      if (!costKey(scope)) return "";
      const fields = ["value", "content_sha256", "agent"];
      const res = await postBounded("memory.get", { ...identity(scope), fields }, options);
      if (!res) return "";
      const found = { sha: String(res.content_sha256 || ""), agent: String(res.agent || "") };
      held = { read: true, row: res.found ? { ...parseClaim(scope.repo.id, res.value), ...found } : null };
      writeSessionState(ROW, sessionId, held);
    }
    const row = held.row;
    const printed = row?.path && row.seconds >= MIN_WHOLE_SECONDS && isFile(path.join(root, row.path));
    return printed ? renderCost(row) : "";
  } catch {
    return "";
  }
}

/** The middle of the seconds of the `samples` (`[tests, seconds]`) that ran
 *  fewer cases than the `tests` of the whole file, a second at least;
 *  undefined for none. A -k run that left no case out is no selection. */
function median(samples, tests) {
  const sorted = (samples || [])
    .filter((sample) => sample[0] < tests)
    .map((sample) => sample[1])
    .sort((a, b) => a - b);
  if (!sorted.length) return undefined;
  return Math.max(1, Math.round((sorted[(sorted.length - 1) >> 1] + sorted[sorted.length >> 1]) / 2));
}

/**
 * The claim to store after a session, or null for none. `runs` holds what
 * the session measured, by each file's path in the checkout: `{ whole,
 * filtered }`. `row` is the repository's row: null for none, `{ sha }` for a
 * value that is not `claim`'s text, which is left as it is, and a claim with
 * `gone` set where the checkout no longer holds its file, which any slow
 * whole run then replaces.
 *
 * The row's own file is revised by the session's runs of it: its whole run,
 * where that is more than a quarter away from the stored seconds, down as
 * well as up, and the middle of its filtered runs, where the row has none or
 * one more than a quarter away. Another file takes the row with a whole run
 * of `MIN_WHOLE_SECONDS` or more that is over a quarter longer than the
 * row's file takes.
 */
export function revised(runs, row) {
  if (row && !row.path) return null;
  const stored = row && !row.gone ? row : null;
  let next = null;
  if (stored) {
    const own = runs[stored.path] || {};
    const whole = own.whole && apart(own.whole.seconds, stored.seconds) ? own.whole : stored;
    const filtered = median(own.filtered, whole.tests);
    const kept = filtered && (!stored.filtered || apart(filtered, stored.filtered)) ? filtered : stored.filtered;
    next = { path: stored.path, tests: whole.tests, seconds: whole.seconds, ...(kept ? { filtered: kept } : {}) };
  }
  const [file, seen] =
    Object.entries(runs)
      .filter(([other, run]) => other !== stored?.path && run.whole)
      .sort((a, b) => b[1].whole.seconds - a[1].whole.seconds)[0] || [];
  if (seen && seen.whole.seconds >= MIN_WHOLE_SECONDS && !(next && seen.whole.seconds <= next.seconds * 1.25)) {
    const filtered = median(seen.filtered, seen.whole.tests);
    next = { path: file, ...seen.whole, ...(filtered ? { filtered } : {}) };
  }
  const same = stored && ["path", "tests", "seconds", "filtered"].every((part) => next[part] === stored[part]);
  return same ? null : next;
}

/** What the session measured, by each file's path in the checkout at
 *  `root`, for the files that are still there and may be sent. */
function measured(state, root) {
  const runs = {};
  for (const [file, seen] of Object.entries(state.files || {})) {
    const rel = isFile(file) ? sendable(pathUnder(root, file)) : "";
    if (rel) runs[rel] = seen;
  }
  return runs;
}

/**
 * The flusher's post that stores what the session measured, or null; the
 * session's cost state is removed either way. Only a session whose prompt
 * read the row stores, a miss included: it knows what it replaces, and where
 * no prompt can read the row no session writes one. One `memory.set` of the
 * repository's key follows where `revised` has a claim: a revision of the
 * row as read (`if_match_sha256`, under the row's agent), else a first row
 * (`absent`). The value names no file to the server (`files: []`), and its
 * class says a tool measured it.
 */
export function costPost(sessionId, cwd, scopeOf) {
  try {
    const state = readSessionState(RUNS, sessionId);
    const held = readSessionState(ROW, sessionId);
    for (const kind of [RUNS, ROW]) removeFile(sessionStatePath(kind, sessionId));
    const root = held.read && state.files ? gitToplevel(cwd) : "";
    const runs = root ? measured(state, root) : {};
    if (!Object.keys(runs).length) return null;
    const row = held.row?.path ? { ...held.row, gone: !isFile(path.join(root, held.row.path)) } : held.row;
    const next = revised(runs, row);
    const scope = next ? scopeOf() : null;
    if (!costKey(scope)) return null;
    const body = {
      ...identity(scope, row?.agent),
      value: claim(scope.repo.id, next),
      tags: [`repo:${scope.repo.id}`, `source:${hookClient()}`, "test-cost"],
      files: [],
      source_class: "external",
      if_match_sha256: row?.sha || "absent",
    };
    return { op: "memory.set", body };
  } catch {
    return null;
  }
}
