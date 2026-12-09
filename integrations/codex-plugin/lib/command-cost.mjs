// What a slow shell command costs in this repository, told to a session
// before it starts one: a build, a type check or a test run of any program
// that takes a minute or more. A session that does not know the cost starts
// the command with the default timeout, has it cut or moved to the background
// there, and spends model requests waiting for it.
//
// The clock is the host's: Claude Code hands the hook of a shell call the
// time the call ran (`duration_ms`) and marks one that reached its timeout.
// The launcher (hooks/loom-record.mjs) notes both for a call that is one
// simple command (`noteCall`), in the session's private state, from the
// prompt that read the repository's row on, where the session's commands are
// counted (`countsRuns` in lib/test-report.mjs). hooks/loom-prompt-rows.mjs
// reads that one memory row by its key at a bug report and prints one line
// for its two costliest commands (`commandsLine`). At the session's end
// hooks/loom-session-memory.mjs hands the row with the session's measures to
// the flusher (`commandsPost`) and removes the session's state
// (`endCommands`). hooks/loom-test-limit.mjs gives a call of a command the
// row holds the timeout it needs (`commandLimit`), where the host starts
// that hook.
//
// A call is read as lib/command-flags.mjs reads one (`commandsOf`), and is
// one command when it holds one simple command after the `cd` that may start
// it, with no redirect to a file: the call's time is then that command's.
// Later stages of its pipeline are left out (`| tail -20`). A pytest run of
// one test file in a session that has the test report is the test cost row's
// (lib/test-cost.mjs), and is not noted here.
//
// A command is named by its program, the bare words that follow it and its
// paths (`shape`), in the folder it ran in. The program is a bare name that
// lib/command-flags.mjs counts, or one of `RUNNERS`: a build tool, a package
// runner or an interpreter, which that library leaves out for their flags.
// `python -m <module>` stands as the program. At most two bare words follow:
// lower-case letters, digits and `:_-`, a subcommand, a target or a script's
// name (`cargo test`, `npm run build`, `make check`). Every later word is a
// flag, a number or a path. Flags and numbers are left out of the name: two
// calls that differ in them are one command. A path holds a `.` or a `/` and
// only letters, digits and `._/@+-`, is relative and climbs to no parent; it
// is sent only where the checkout's HEAD holds it (`sendable`). A call with
// any other word has no name: its time counts only among the other runs of
// the commands it extends.
//
// What leaves the machine is each named command, its folder under the
// checkout, and seconds, under the repository's id, where the secret
// redaction leaves the row's text as it is. The session's state holds the
// same names and no other text of a command.

import fs from "node:fs";
import path from "node:path";

import { commandsOf, INTERPRETER, OTHER_COMMAND, OUTSIDE, own, PROGRAM } from "./command-flags.mjs";
import { git, gitToplevel, isDirectory, pathUnder, redactSecrets } from "./loom-client.mjs";
import { heldRow, rowPost } from "./repo-row.mjs";
import { READ_PROGRAMS } from "./shell-command.mjs";
import {
  apart,
  CALL_TIMEOUT_SECONDS,
  longer,
  MAX_CALL_TIMEOUT_SECONDS,
  MIN_WHOLE_SECONDS,
  mostTimeout,
  neededSeconds,
} from "./test-cost.mjs";
import { fileRun } from "./test-gate.mjs";
import { conventionsOn, seenReport } from "./test-report.mjs";
import { readPrivateFile, readSessionState, removeFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

// Programs whose time is the repository's and that lib/command-flags.mjs
// leaves out: a build tool, a package runner, an interpreter given a script.
export const RUNNERS = new Set(
  (
    "npm pnpm yarn cargo go make just rake tox nox invoke ninja cmake gradle mvn bazel " +
    "uv poetry pdm hatch pipenv npx bunx node deno bun tsx"
  ).split(" "),
);
// A program that only waits.
const IDLE = new Set(["sleep", "wait"]);
const SUB = /^[a-z][a-z0-9:_-]{0,39}$/;
const MODULE = /^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$/;
// A word that is no part of a command's name: a flag, alone or with a number
// as its value, a lone `--`, or a number.
const UNNAMED = /^(?:--|-{1,2}[A-Za-z][\w-]*(?:=\d{1,6}[a-z]?)?|\d{1,6}[a-z]?)$/;
const PATH_WORD = /^(?![-/])[\w./@+-]+$/;
// Every package or target, as a build tool writes it.
const WHOLE = new Set([".", "./...", "//..."]);
const MAX_SUBS = 2;
const MAX_WORDS = 16;
const MAX_COMMAND = 120;
const MAX_CALL = 8 * 1024;
// The commands a row holds, and the ones a prompt is told.
const MAX_COMMANDS = 4;
const MAX_LINES = 2;
const MAX_VALUE = 2048;
// A call shorter than this is noted nowhere.
const MIN_NOTED_SECONDS = 1;
const MAX_STATE_BYTES = 64 * 1024;

// The session's calls, one line each: `{ dir, lead, command, seconds, over,
// ok }`, with "" as the `command` of a call that has no name. A call adds one
// line and rewrites none, so calls whose hooks run at the same time are all
// noted.
const CALLS = "command-cost";
const callsPath = (sessionId) => sessionStatePath(CALLS, sessionId, { ext: ".jsonl" });
// The repository's row as the session read it (`heldRow` in
// lib/repo-row.mjs). Its `entries` are null for a value that is not `claim`'s
// text.
const ROW = "command-cost-row";

/** Whether calls of `program` are timed. */
const timed = (program) =>
  PROGRAM.test(program) &&
  !(program in Object.prototype) &&
  !READ_PROGRAMS.has(program) &&
  !IDLE.has(program) &&
  (RUNNERS.has(program) || !(OTHER_COMMAND.has(program) || OUTSIDE.has(program)));

/** Whether `word` is a path a command's name may hold. */
const pathWord = (word) =>
  WHOLE.has(word) || (PATH_WORD.test(word) && /[./]/.test(word) && !word.split("/").includes(".."));

/**
 * What the `words` of one simple command name (the rules are above): `lead`,
 * the program and the bare words after it, the `paths`, and `command`, the
 * two joined, or "" where a word is none of a flag, a number and a path, or
 * the name is over `MAX_COMMAND` or changed by the secret redaction. null
 * for a program that is not timed.
 */
export function shape(words) {
  const [program, ...rest] = words;
  if (!program || words.length > MAX_WORDS || !timed(program)) return null;
  const lead = [program];
  if (INTERPRETER.test(program) && rest[0] === "-m" && MODULE.test(rest[1] || "")) lead.push(...rest.splice(0, 2));
  const head = lead.length;
  while (lead.length - head < MAX_SUBS && SUB.test(rest[0] || "")) lead.push(rest.shift());
  const paths = rest.filter((word) => !UNNAMED.test(word));
  const command = paths.every(pathWord) ? [...lead, ...paths].join(" ") : "";
  const sent = command.length <= MAX_COMMAND && redactSecrets(command) === command;
  return { lead: lead.join(" "), paths: sent ? paths : [], command: sent ? command : "" };
}

/** The one command of the shell call `command`: its `shape`, the folder the
 *  `cd` that starts the call changed to (`dir`, "" for none) and whether its
 *  output went through a pipeline (`piped`); null for a call that is not
 *  read, holds another command or a redirect to a file, or starts a program
 *  that is not timed. */
export function commandOf(command) {
  const text = String(command || "");
  const all = text.length <= MAX_CALL ? commandsOf(text) : null;
  if (all?.length !== 1 || !all[0].read) return null;
  const found = shape(all[0].words);
  return found && { ...found, dir: all[0].cwd, piped: all[0].piped };
}

/**
 * The folder a call ran in, as a path under the checkout at `root` ("" for
 * the root), or null for one that is not the checkout's own (`own` in
 * lib/command-flags.mjs). `cwd` is the payload's folder and `dir` the path
 * the call's `cd` changed to, "" for none. The payload's folder is the
 * session's before the call or after it: after a `cd` to a relative path the
 * folder is that path from the payload's, where a folder is there, or the
 * payload's own, where it ends in that path. Where both hold or neither, the
 * folder is not known.
 */
function folder(root, cwd, dir) {
  const here = pathUnder(root, cwd);
  let at = here;
  if (dir) {
    const to = path.resolve(cwd, dir);
    const tail = path.posix.normalize(dir).replace(/\/$/, "");
    const moved = !path.isAbsolute(dir) && here !== null && (here === tail || here.endsWith(`/${tail}`));
    if (moved === isDirectory(to)) return null;
    at = moved ? here : pathUnder(root, to);
  }
  return own(root, at) ? at : null;
}

/** The seconds after which the call of `payload` reached its timeout, 0 for
 *  a call that ended before it: the host moved it to the background there
 *  (`timedOutAfterMs`) or ended it, and says so in the failure's text. */
function cutAfter(payload) {
  const moved = Number(payload.tool_response?.timedOutAfterMs);
  if (moved > 0) return moved / 1000;
  return /^Command timed out after /m.test(String(payload.error || "")) ? payload.duration_ms / 1000 : 0;
}

/**
 * Note the shell call of `payload`, a PostToolUse or PostToolUseFailure of
 * the Bash tool, in the session's state: where the host gave the call's
 * time, the call ran in the foreground and was not interrupted, it is one
 * command (`commandOf`) in a folder of the checkout of the row the session
 * read (`folder`), and it ran `MIN_NOTED_SECONDS` or reached its timeout.
 * `passed` says the call did not fail. A call whose output went through a
 * pipeline shows the last stage's status, and is noted as one that may have
 * failed.
 */
export function noteCall(sessionId, payload, passed) {
  try {
    const input = payload.tool_input || {};
    const ms = payload.duration_ms;
    if (!sessionId || !(ms >= 0) || input.run_in_background || payload.is_interrupt) return;
    const held = readSessionState(ROW, sessionId);
    const found = held.read ? commandOf(input.command) : null;
    if (!found || (seenReport(sessionId) && fileRun(input.command))) return;
    const dir = folder(held.root, payload.cwd || process.cwd(), found.dir);
    const over = cutAfter(payload);
    const seconds = Math.round(over || ms / 1000);
    if (dir === null || seconds < MIN_NOTED_SECONDS) return;
    const file = callsPath(sessionId);
    if (fs.statSync(file, { throwIfNoEntry: false })?.size > MAX_STATE_BYTES) return;
    const call = { dir, lead: found.lead, command: found.command, seconds, over: over > 0, ok: passed && !found.piped };
    writePrivateFile(file, `${JSON.stringify(call)}\n`, { append: true });
  } catch {
    /* nothing noted */
  }
}

/** The session's calls, in order; a last line with no line end is being
 *  written, and is not read. */
function readCalls(sessionId) {
  try {
    return readPrivateFile(callsPath(sessionId))
      .split("\n")
      .slice(0, -1)
      .map((line) => JSON.parse(line));
  } catch {
    return [];
  }
}

/** The middle of `seconds`, a second at least; undefined for none. */
function median(seconds) {
  const sorted = [...seconds].sort((a, b) => a - b);
  if (!sorted.length) return undefined;
  return Math.max(1, Math.round((sorted[(sorted.length - 1) >> 1] + sorted[sorted.length >> 1]) / 2));
}

/**
 * What a session's `calls` say of each command they name, `{ dir, command,
 * passed?, ended?, over?, other? }`: the seconds of its longest call that
 * did not fail, of its longest that ended in its call either way, the
 * longest timeout a call of it reached, and the middle of the seconds of
 * the other runs: the calls in its folder that ended and whose words start
 * with the command's program and bare words, whatever follows them.
 */
export function measured(calls) {
  const commands = new Map();
  const most = (seen, part, seconds) => ({ ...seen, [part]: Math.max(seen[part] ?? 0, seconds) });
  for (const call of calls.filter((one) => one.command)) {
    const key = `${call.dir}\0${call.command}`;
    let seen = commands.get(key) || { dir: call.dir, command: call.command, lead: call.lead };
    if (call.over) seen = most(seen, "over", call.seconds);
    else seen = most(call.ok ? most(seen, "passed", call.seconds) : seen, "ended", call.seconds);
    commands.set(key, seen);
  }
  return [...commands.values()].map(({ lead, ...seen }) => {
    const others = calls.filter(
      (call) =>
        !call.over &&
        call.dir === seen.dir &&
        call.command !== seen.command &&
        (call.lead === lead || call.lead.startsWith(`${lead} `)),
    );
    const other = median(others.map((call) => call.seconds));
    return other === undefined ? seen : { ...seen, other };
  });
}

/** What an entry of a row costs, in seconds: a measure, or the timeout its
 *  command ran past. */
const cost = (entry) => entry.seconds ?? entry.over;

/**
 * The entry of a command after a session, from the row's `entry` (null for
 * a command the row does not hold) and what the session `seen` of it
 * (`measured`): `entry` itself for no change, and null for a command that no
 * longer takes `MIN_WHOLE_SECONDS`.
 *
 * A call that did not fail measures the command, where the entry has no
 * measure or one more than a quarter and two seconds away (`apart`), down as
 * well as up. A call that failed, or whose status a pipeline hid, may have
 * stopped early: it only raises the measure. A timeout the command reached
 * that is longer than what the entry holds takes the measure's place. The
 * other runs are told where they take half of that or less.
 */
function revisedEntry(entry, seen) {
  let { seconds, over } = entry || {};
  const far = (took) => seconds === undefined || apart(took, seconds);
  if (seen.passed !== undefined && far(seen.passed)) seconds = seen.passed;
  else if (seen.ended > (seconds ?? over ?? 0) && far(seen.ended)) seconds = seen.ended;
  if (seconds !== undefined) over = undefined;
  if (seen.over > (seconds ?? over ?? 0)) [seconds, over] = [undefined, seen.over];
  const took = seconds ?? over;
  if (!(took >= MIN_WHOLE_SECONDS)) return null;
  const kept = entry?.other;
  const told = seen.other !== undefined && (kept === undefined || apart(seen.other, kept)) ? seen.other : kept;
  const other = told * 2 <= took ? { other: told } : {};
  const next = { dir: seen.dir, command: seen.command, ...(over === undefined ? { seconds } : { over }), ...other };
  const same = entry && ["seconds", "over", "other"].every((part) => next[part] === entry[part]);
  return same ? entry : next;
}

/**
 * The row's entries after a session, or null for no change. `seen` is what
 * the session measured (`measured`) and `entries` the row as the session
 * read it, with `gone` set on an entry whose folder or path the checkout no
 * longer holds, which is dropped. An entry the session measured is revised
 * (`revisedEntry`). A command the row does not hold enters it where it takes
 * `MIN_WHOLE_SECONDS`: into a free place of the row's `MAX_COMMANDS`, else
 * in the place of the row's cheapest command where it costs over a quarter
 * more.
 */
export function revised(seen, entries) {
  const of = (entry) => seen.find((one) => one.dir === entry.dir && one.command === entry.command);
  const next = [];
  let changed = false;
  for (const entry of entries) {
    const now = entry.gone ? null : of(entry) ? revisedEntry(entry, of(entry)) : entry;
    changed ||= now !== entry;
    if (now) next.push(now);
  }
  for (const one of seen) {
    const fresh = entries.some((entry) => of(entry) === one) ? null : revisedEntry(null, one);
    if (!fresh) continue;
    const least = next.reduce((low, entry, at) => (low < 0 || cost(entry) < cost(next[low]) ? at : low), -1);
    if (next.length < MAX_COMMANDS) next.push(fresh);
    else if (cost(fresh) > cost(next[least]) * 1.25) next[least] = fresh;
    else continue;
    changed = true;
  }
  return changed ? next : null;
}

const NONE = "no shell command takes a minute or more";

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim. It names the repository by the tag a session is told at its start,
 *  so recall in another repository of the namespace does not serve it as
 *  that repository's. */
export function claim(repo, entries) {
  const each = entries.map(({ dir, command, seconds, over, other }) => {
    const took = seconds === undefined ? `ran past a timeout of ${over} s` : `takes about ${seconds} s`;
    return `\`${command}\`${dir ? ` in ${dir}` : ""} ${took}${other ? `, its other runs about ${other} s` : ""}`;
  });
  const said = each.length ? `shell commands that take a minute or more: ${each.join("; ")}` : NONE;
  return `In the repository tagged repo:${repo}, ${said}.`;
}

const CLAIM = /^In the repository tagged repo:(\w+), (?:shell commands that take a minute or more: (.+)|(no .+))\.$/;
const ENTRY =
  /^`([^`]+)`(?: in ([\w./@+-]+))? (takes about|ran past a timeout of) (\d{1,6}) s(?:, its other runs about (\d{1,6}) s)?$/;

/** The entries a row's value claims of the repository whose id is `repo`,
 *  `{ dir, command, seconds | over, other? }` each; null for a value that is
 *  not `claim`'s text: a command that is not its own name (`shape`), a
 *  folder that is no plain path under the checkout, a cost under
 *  `MIN_WHOLE_SECONDS`, other runs that take over half of it, a command
 *  twice, or more than `MAX_COMMANDS`. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" && value.length <= MAX_VALUE ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo || (found[3] && found[3] !== NONE)) return null;
  const all = (found[2] ? found[2].split("; ") : []).map((text) => {
    const part = ENTRY.exec(text);
    if (!part || shape(part[1].split(" "))?.command !== part[1]) return null;
    const dir = part[2] || "";
    if (dir && (path.posix.normalize(dir) !== dir || dir.endsWith("/") || !pathWord(`${dir}/`))) return null;
    const [took, other] = [Number(part[4]), Number(part[5] || 0)];
    if (took < MIN_WHOLE_SECONDS || other * 2 > took || (part[5] && !other)) return null;
    const measure = part[3] === "takes about" ? { seconds: took } : { over: took };
    return { dir, command: part[1], ...measure, ...(other ? { other } : {}) };
  });
  const distinct = new Set(all.map((entry) => entry && `${entry.dir}\0${entry.command}`));
  return all.length <= MAX_COMMANDS && !all.includes(null) && distinct.size === all.length ? all : null;
}

/** Whether the checkout at `root` holds the folder of `entry` and each path
 *  its command names. */
function there(root, { dir, command }) {
  const at = path.join(root, dir);
  const paths = shape(command.split(" "))?.paths || [];
  return isDirectory(at) && paths.every((word) => WHOLE.has(word) || fs.existsSync(path.join(at, word)));
}

/** The entries of a row a prompt is told, in the checkout at `root`: the
 *  `MAX_LINES` costliest whose folder and paths are there. */
export function handed(entries, root) {
  return entries
    .filter((entry) => there(root, entry))
    .sort((a, b) => cost(b) - cost(a))
    .slice(0, MAX_LINES);
}

/** What a prompt's line says of one entry. It is made of the entry's parts
 *  and never of the stored text, so a row written by another hand adds no
 *  sentence. */
export function renderCommand({ dir, command, seconds, over, other }) {
  const named = `\`${command}\`${dir ? ` in ${dir}` : ""}`;
  const rest = other ? ` Other ${shape(command.split(" ")).lead} runs took about ${other} s.` : "";
  if (seconds === undefined) return `${named} ran past a shell call timeout of ${over * 1000} ms.${rest}`;
  const timeout = neededSeconds(seconds);
  const limit =
    timeout <= MAX_CALL_TIMEOUT_SECONDS
      ? `the default ${CALL_TIMEOUT_SECONDS * 1000} ms`
      : `the longest a call can ask for, ${MAX_CALL_TIMEOUT_SECONDS * 1000} ms`;
  const needs =
    timeout > CALL_TIMEOUT_SECONDS
      ? ` A call of it needs a timeout of about ${timeout * 1000} ms, more than ${limit}.`
      : "";
  return `${named} takes about ${seconds} s.${needs}${rest}`;
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`. */
export const commandsKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/command-cost/shell` : "");

/**
 * The line for a prompt of a session that is told (`conventionsOn` in
 * lib/test-report.mjs), in the checkout at `root`, or "": what the
 * repository's row says of the commands it hands (`handed`). It goes under
 * the command conventions lines, and the row is read and kept in the
 * session's state as theirs is (`heldRow` in lib/repo-row.mjs).
 */
export async function commandsLine(sessionId, root, scopeOf, options) {
  try {
    if (!conventionsOn()) return "";
    const parse = (repo, value) => ({ entries: parseClaim(repo, value) });
    const held = await heldRow(ROW, sessionId, root, scopeOf, commandsKey, parse, options);
    const told = handed(held?.row?.entries || [], root).map(renderCommand);
    return told.length
      ? `Command cost in this repository (measured in earlier sessions, flags left out): ${told.join(" ")}`
      : "";
  } catch {
    return "";
  }
}

/**
 * The timeout, in ms, to give the shell call of `input` (a Bash tool's input)
 * in the session's folder `cwd`, or 0 to leave the call as it is. A call is
 * given one where it is one command (`commandOf`) that the row the session
 * read holds, in that command's folder and in the foreground, and it has
 * less than the command needs (`longer` in lib/test-cost.mjs): one and a
 * half times its measure, or the most a call can ask for where the row holds
 * only a shorter timeout the command ran past.
 */
export function commandLimit(sessionId, input, cwd, env = process.env) {
  const held = readSessionState(ROW, sessionId);
  const found = held.row?.entries && !input.run_in_background ? commandOf(input.command) : null;
  if (!found?.command) return 0;
  const dir = folder(held.root, cwd, found.dir);
  const entry = held.row.entries.find((one) => one.dir === dir && one.command === found.command);
  if (!entry) return 0;
  const most = mostTimeout(env);
  const needed =
    entry.seconds === undefined ? (entry.over * 1000 < most ? most : 0) : neededSeconds(entry.seconds) * 1000;
  return longer(needed, input, env);
}

/** The measures of `seen` whose paths may be sent: each is one the HEAD of
 *  the checkout at `root` holds, a file or a folder, from the command's own
 *  folder (one bounded `git ls-tree` for all of them). A path of another
 *  checkout under the root, one git ignores and one no commit holds yet are
 *  not listed. A git call that fails keeps only the commands with no path. */
function sendable(root, seen) {
  const pathsOf = ({ dir, command }) =>
    (shape(command.split(" "))?.paths || [])
      .filter((word) => !WHOLE.has(word))
      .map((word) => path.posix.join(dir, word).replace(/\/$/, ""));
  const asked = [...new Set(seen.flatMap(pathsOf))];
  if (!asked.length) return seen;
  const listed = git(["ls-tree", "--name-only", "-z", "HEAD", "--", ...asked], root, {
    timeoutMs: 1000,
    raw: true,
  }).split("\0");
  return seen.filter((one) => pathsOf(one).every((file) => listed.includes(file)));
}

/**
 * The flusher's post that stores the row with what the session measured
 * (`rowPost` in lib/repo-row.mjs), or null: one `memory.set` where `revised`
 * changes the row the session read, a miss included, and the session ends in
 * that row's checkout. A row another session wrote since refuses it. A row
 * whose value is not `claim`'s text is left as it is. The value is sent only
 * where the secret redaction leaves it as it is.
 */
export function commandsPost(sessionId, cwd) {
  try {
    const held = readSessionState(ROW, sessionId);
    const calls = held.read && !(held.row && !held.row.entries) ? readCalls(sessionId) : [];
    const root = calls.length ? gitToplevel(cwd) : "";
    if (!root || held.root !== root) return null;
    const entries = (held.row?.entries || []).map((entry) => (there(root, entry) ? entry : { ...entry, gone: true }));
    const next = revised(sendable(root, measured(calls)), entries);
    if (!next) return null;
    const value = claim(held.repo, next);
    const programs = [...new Set(next.map((entry) => entry.command.split(" ")[0]))];
    // A row of no command still names something: one stored with no entity
    // has a model asked for them.
    return redactSecrets(value) === value
      ? rowPost(held, value, "command-cost", programs.length ? programs : ["shell"])
      : null;
  } catch {
    return null;
  }
}

/** Remove the session's state. It goes with the session, whatever the
 *  session stores. */
export function endCommands(sessionId) {
  for (const file of [callsPath(sessionId), sessionStatePath(ROW, sessionId)]) removeFile(file);
}
