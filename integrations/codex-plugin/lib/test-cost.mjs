// What a whole run of a slow test file costs in this repository, told to a
// session before it chooses how to check a change. A session that does not
// know the cost runs the whole file where a selection of it answers in
// seconds.
//
// The number is in the result file the test report has pytest write
// (lib/test-report.mjs): its first testsuite holds the case count and the
// run's seconds. hooks/loom-test-report.mjs notes them for a command that is
// one pytest run of one test file (`noteCommand`), in the session's private
// state: the costliest whole run that passed, and the times of the runs of a
// selection of each file. A run that outlives its shell call writes the file
// after that call's hook ran, so the launcher reads it once more before it
// removes the file at the session's end (`settleRun`).
//
// At the session's end hooks/loom-session-memory.mjs hands one memory row a
// repository to the flusher (`costPost`): a whole run of 60 s or more, where
// the session read no row, or one whose seconds differ by more than a
// quarter. hooks/loom-prompt-pack.mjs reads the row by its key beside a bug
// report's search and prints one line under the pointers (`costLine`).
//
// What leaves the machine is the file's path as pytest names it, a case
// count and seconds, under the repository's id. A path that is absolute,
// leaves the checkout, holds a character outside letters, digits and `._/-`,
// is over 160 characters or is changed by the secret redaction is not noted.

import { hookClient, postBounded, redactSecrets } from "./loom-client.mjs";
import { newReport, runCost, seenReport } from "./test-report.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";

// A whole run shorter than this is not worth a line in a prompt.
export const MIN_WHOLE_SECONDS = 60;
// The default limit of one shell call under Claude Code.
const CALL_LIMIT_SECONDS = 120;
const MAX_PATH = 160;
// The files whose selected runs a session's state holds, and the runs of each.
const MAX_FILES = 8;
const MAX_SAMPLES = 15;

// The session's runs: `{ pending, whole, filtered }`.
const RUNS = "test-cost";
// The repository's row as the session read it: `{ read, row }`.
const ROW = "test-cost-row";

/** `file` when it may be sent, else "". */
function sendable(file) {
  const p = String(file || "");
  const plain = p.length <= MAX_PATH && /^(?!\/)[\w./-]+\.py$/.test(p) && !p.split("/").includes("..");
  return plain && redactSecrets(p) === p ? p : "";
}

/** Whether a report's `file` (from pytest's root) is the file a command
 *  names as `path` (from the folder the command ran in). */
function sameFile(file, path) {
  const named = path.replace(/^\.\//, "");
  return file === named || file.endsWith(`/${named}`) || named.endsWith(`/${file}`);
}

/** Add what `run` cost to `state`, from the head of the report it wrote. A
 *  report whose first case is in another file is another run's. A whole run
 *  counts when no case failed: one that stopped at a failure took less. */
function add(state, run, head) {
  const cost = runCost(head);
  const file = sendable(cost?.file);
  if (!file || !sameFile(file, run.path)) return;
  if (run.whole) {
    if (!cost.failed && cost.seconds > (state.whole?.seconds ?? -1)) {
      state.whole = { path: file, tests: cost.tests, seconds: cost.seconds };
    }
    return;
  }
  const filtered = { ...state.filtered };
  filtered[file] = [...(filtered[file] || []), cost.seconds].slice(-MAX_SAMPLES);
  state.filtered = Object.fromEntries(Object.entries(filtered).slice(-MAX_FILES));
}

/**
 * Note the shell command the test report was read for. `run` is the
 * command's one-file pytest run (`fileRun` in lib/test-gate.mjs) or null, and
 * `head` the head of the report when a run wrote it since the session's last
 * read, else null.
 *
 * The report is this command's when its output shows pytest's summary. A
 * run whose output shows none has not ended: it is kept as the session's
 * pending run, and a report that comes with a later command of the same run
 * (the same file, whole or selected alike) is counted as that run's. Any
 * other command drops the pending run: a report after it could be either's.
 */
export function noteCommand(sessionId, run, head) {
  try {
    const state = readSessionState(RUNS, sessionId);
    const pending = state.pending;
    if (!run && !pending) return;
    const open = Boolean(run && !run.ended);
    const again = Boolean(open && pending && pending.path === run.path && pending.whole === run.whole);
    if (head && run && (run.ended || again)) add(state, run, head);
    state.pending = open && (!pending || again) ? { path: run.path, whole: run.whole } : undefined;
    writeSessionState(RUNS, sessionId, state);
  } catch {
    /* nothing noted */
  }
}

/** At the session's end, before its report is removed: a report written
 *  since the session's last read is the pending run's. One bounded read of
 *  the session's own file. */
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

/** The row's value: one plain-text claim. */
export function claim({ path, tests, seconds, filtered }) {
  const whole = `A whole run of ${path} collects about ${tests} cases and takes about ${seconds} s`;
  return filtered ? `${whole}; a run of it filtered with -k takes about ${filtered} s.` : `${whole}.`;
}

const CLAIM =
  /^A whole run of ([\w./-]+\.py) collects about (\d{1,9}) cases and takes about (\d{1,6}) s(?:; a run of it filtered with -k takes about (\d{1,6}) s)?\.$/;

/** What a row's value claims, `{ path, tests, seconds, filtered? }`; null for
 *  a value that is not `claim`'s text. */
export function parseClaim(value) {
  const found = typeof value === "string" ? CLAIM.exec(value) : null;
  if (!found || !sendable(found[1])) return null;
  const filtered = found[4] ? { filtered: Number(found[4]) } : {};
  return { path: found[1], tests: Number(found[2]), seconds: Number(found[3]), ...filtered };
}

/** The line a prompt carries. It is made of the claim's parts and never of
 *  the stored text, so a row written by another hand adds no sentence. */
export function renderCost({ path, tests, seconds, filtered }) {
  const limit = seconds > CALL_LIMIT_SECONDS ? `, longer than the ${CALL_LIMIT_SECONDS} s limit of a shell call` : "";
  return (
    `Test cost in this repository (measured in earlier sessions): a whole run of ${path} collects about ${tests} ` +
    `cases and takes about ${seconds} s${limit}.` +
    (filtered ? ` A run filtered with -k takes about ${filtered} s.` : "") +
    " Check a change with -k selections of the cases it affects."
  );
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`, the runner as the id. */
export const costKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/test-cost/pytest` : "");

const identity = (scope) => ({
  org: scope.org,
  namespace: scope.namespace,
  agent: scope.agent,
  memory_key: costKey(scope),
});

/**
 * The line for a prompt of a session that has the test report, or "": the
 * repository's row, read once a session (`memory.get` by key, bounded by
 * `options.timeoutMs`) and kept in the session's state, a miss too.
 * `scopeOf()` is asked only for that read. An answer that does not come, an
 * error and a row that is not `claim`'s text give no line; a later prompt
 * asks again only after the first two.
 */
export async function costLine(sessionId, scopeOf, options) {
  try {
    if (!seenReport(sessionId)) return "";
    let held = readSessionState(ROW, sessionId);
    if (!held.read) {
      const scope = scopeOf();
      if (!costKey(scope)) return "";
      const res = await postBounded("memory.get", { ...identity(scope), fields: ["value", "content_sha256"] }, options);
      if (!res) return "";
      const row = res.found ? { ...parseClaim(res.value), sha: String(res.content_sha256 || "") } : null;
      held = { read: true, row };
      writeSessionState(ROW, sessionId, held);
    }
    return held.row?.path ? renderCost(held.row) : "";
  } catch {
    return "";
  }
}

/** The middle of `seconds`, a second at least; undefined for none. */
function median(seconds) {
  const sorted = [...(seconds || [])].sort((a, b) => a - b);
  if (!sorted.length) return undefined;
  return Math.max(1, Math.round((sorted[(sorted.length - 1) >> 1] + sorted[sorted.length >> 1]) / 2));
}

/**
 * The claim to store after a session whose runs are `state`, or null for
 * none. `row` is the repository's row as the session read it: undefined for
 * no read, null for a miss, `{ sha }` for a value that is not `claim`'s text,
 * which is left as it is.
 *
 * The session's costliest whole run is stored when it took
 * `MIN_WHOLE_SECONDS` or more and there is no row, the row's seconds for the
 * same file differ from it by more than a quarter, or the row is another
 * file's and this one took over a quarter longer. Otherwise a row with no
 * time for a selected run gets the session's, when it has one for the row's
 * file.
 */
export function revised(state, row) {
  if (row && !row.path) return null;
  const whole = state.whole;
  if (whole && whole.seconds >= MIN_WHOLE_SECONDS) {
    const apart = row && Math.abs(whole.seconds - row.seconds) > row.seconds / 4;
    if (!row || (whole.path === row.path ? apart : whole.seconds > row.seconds * 1.25)) {
      const filtered = median(state.filtered?.[whole.path]) ?? (row?.path === whole.path ? row.filtered : undefined);
      return { ...whole, ...(filtered ? { filtered } : {}) };
    }
  }
  const filtered = row && !row.filtered ? median(state.filtered?.[row.path]) : undefined;
  return filtered ? { path: row.path, tests: row.tests, seconds: row.seconds, filtered } : null;
}

/**
 * The flusher's post that stores what the session measured, or null; the
 * session's cost state is removed either way. One `memory.set` of the
 * repository's key: a revision of the row the session read
 * (`if_match_sha256`), else a first row (`absent`, which a session that read
 * none sends too, and the server refuses where a row is there). The value
 * names no file to the server (`files: []`), and its class says a tool
 * measured it.
 */
export function costPost(sessionId, scopeOf) {
  try {
    const state = readSessionState(RUNS, sessionId);
    const held = readSessionState(ROW, sessionId);
    for (const kind of [RUNS, ROW]) removeFile(sessionStatePath(kind, sessionId));
    const next = revised(state, held.read ? held.row : undefined);
    const scope = next ? scopeOf() : null;
    if (!costKey(scope)) return null;
    const body = {
      ...identity(scope),
      value: claim(next),
      tags: [`repo:${scope.repo.id}`, `source:${hookClient()}`, "test-cost"],
      files: [],
      source_class: "external",
      if_match_sha256: held.row?.sha || "absent",
    };
    return { op: "memory.set", body };
  } catch {
    return null;
  }
}
