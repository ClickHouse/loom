// What a slow shell command costs in this repository, told to a session
// before it starts one: a build, a type check or a test run of any program
// that takes a minute or more. A session that does not know the cost starts
// the command with the default timeout, has it cut or moved to the background
// there, and spends model requests waiting for it.
//
// The clock is the host's: Claude Code hands the hook of a shell call the
// time the call ran (`duration_ms`) and marks one that reached its timeout.
// The launcher (hooks/loom-record.mjs) notes a call that is one simple
// command and took a minute or reached its timeout (`noteCall`), in the
// session's private state, from the prompt that read the repository's row
// on, where the session's commands are counted (`countsRuns` in
// lib/test-report.mjs). hooks/loom-prompt-rows.mjs
// reads that one memory row by its key at a bug report and prints one line
// for its two costliest commands (`commandsLine`). At the session's end
// hooks/loom-session-memory.mjs hands the row with the session's measures to
// the flusher (`commandsPost`) and removes the session's state
// (`endCommands`). hooks/loom-test-limit.mjs gives a call of a command the
// row holds the timeout it needs (`commandLimit`), where the host starts
// that hook.
//
// The row keeps the longest time a command took, whether its call failed or
// not, or the longest timeout it ran past where no call of it ended after
// longer. A build that finds its outputs made and a test run that finds its
// results cached end sooner, so a shorter call lowers nothing.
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
// any other word has no name and is not noted, and neither is one whose path
// follows a flag with no value of its own: the path may be that flag's
// value (`tsc -p tsconfig.json`).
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
// A flag with no value of its own: the word after it may be its value.
const BARE_FLAG = /^-{1,2}[A-Za-z][\w-]*$/;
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

// The session's noted calls, one line each: `{ dir, command, seconds, over }`.
// A call adds one line and rewrites none, so calls whose hooks run at the
// same time are all noted.
const CALLS = "command-cost";
const callsPath = (sessionId) => sessionStatePath(CALLS, sessionId, { ext: ".jsonl" });
// The repository's row as the session read it (`heldRow` in
// lib/repo-row.mjs). Its `entries` are null for a value that is not `claim`'s
// text.
const ROW = "command-cost-row";

/** Whether calls of `program` are timed. */
const timed = (program) =>
  PROGRAM.test(program) &&
  !READ_PROGRAMS.has(program) &&
  !IDLE.has(program) &&
  (RUNNERS.has(program) || !(OTHER_COMMAND.has(program) || OUTSIDE.has(program)));

/** Whether `word` is a path a command's name may hold. */
const pathWord = (word) =>
  WHOLE.has(word) || (PATH_WORD.test(word) && /[./]/.test(word) && !word.split("/").includes(".."));

/**
 * What the `words` of one simple command name (the rules are above):
 * `command`, the program, the bare words after it and the `paths`. null for
 * a program that is not timed, a word that is none of a flag, a number and a
 * path, a path after a flag with no value of its own, and a name over
 * `MAX_COMMAND` or changed by the secret redaction.
 */
export function shape(words) {
  const [program, ...rest] = words;
  if (!program || words.length > MAX_WORDS || !timed(program)) return null;
  const lead = [program];
  if (INTERPRETER.test(program) && rest[0] === "-m" && MODULE.test(rest[1] || "")) lead.push(...rest.splice(0, 2));
  const head = lead.length;
  while (lead.length - head < MAX_SUBS && SUB.test(rest[0] || "")) lead.push(rest.shift());
  const named = (word, at) => UNNAMED.test(word) || (pathWord(word) && !BARE_FLAG.test(rest[at - 1] || ""));
  if (!rest.every(named)) return null;
  const paths = rest.filter((word) => !UNNAMED.test(word));
  const command = [...lead, ...paths].join(" ");
  return command.length <= MAX_COMMAND && redactSecrets(command) === command ? { command, paths } : null;
}

/** The one command of the shell call `command`: its `shape` and the folder
 *  the `cd` that starts the call changed to (`dir`, "" for none); null for a
 *  call that is not read, holds another command or a redirect to a file, or
 *  has no name. A line end, a `;` or a comment line around the command adds
 *  no command. */
export function commandOf(command) {
  const text = String(command || "");
  const all = text.length <= MAX_CALL ? commandsOf(text)?.filter((one) => one.words.length) : null;
  if (all?.length !== 1 || !all[0].read) return null;
  const found = shape(all[0].words);
  return found && { ...found, dir: all[0].cwd };
}

/**
 * The folder a call ran in, as a path under the checkout at `root` ("" for
 * the root), or null for one that is not the checkout's own (`own` in
 * lib/command-flags.mjs). `cwd` is the payload's folder and `dir` the path
 * the call's `cd` changed to, "" for none. The payload's folder is the
 * session's before the call or after it: after a `cd` to a relative path the
 * folder is that path from the payload's, where a folder is there, or the
 * payload's own, where it ends in that path. Where both hold or neither, or
 * the path climbs to a parent, the folder is not known.
 */
function folder(root, cwd, dir) {
  const here = pathUnder(root, cwd);
  let at = here;
  if (dir.split("/").includes("..")) return null;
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

/** Whether `dir`, a folder under the checkout ("" for its root), is one a
 *  row's claim can name: a plain relative path of the characters a path
 *  word holds, no longer than a command's name. */
const plainDir = (dir) =>
  !dir || (dir.length <= MAX_COMMAND && !dir.endsWith("/") && path.posix.normalize(dir) === dir && pathWord(`${dir}/`));

/**
 * Note the shell call of `payload`, a PostToolUse or PostToolUseFailure of
 * the Bash tool, in the session's state: where the host gave the call's
 * time, the call took `MIN_WHOLE_SECONDS` or reached a timeout that long, it
 * ran in the foreground until it ended or reached its timeout (a call the
 * person stopped or moved to the background has no time of its own), and it
 * is one command (`commandOf`) in a folder of the checkout of the row the
 * session read (`folder`) that a claim can name.
 */
export function noteCall(sessionId, payload) {
  try {
    const input = payload.tool_input || {};
    const reply = payload.tool_response || {};
    const over = cutAfter(payload);
    const seconds = Math.round(over || payload.duration_ms / 1000);
    const stopped = payload.is_interrupt || reply.interrupted || (reply.backgroundTaskId && !over);
    if (!sessionId || !(seconds >= MIN_WHOLE_SECONDS) || input.run_in_background || stopped) return;
    const held = readSessionState(ROW, sessionId);
    const found = held.read ? commandOf(input.command) : null;
    if (!found || (seenReport(sessionId) && fileRun(input.command))) return;
    const dir = folder(held.root, payload.cwd || process.cwd(), found.dir);
    if (dir === null || !plainDir(dir)) return;
    const call = { dir, command: found.command, seconds, over: over > 0 };
    writePrivateFile(callsPath(sessionId), `${JSON.stringify(call)}\n`, { append: true });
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

/**
 * What a session's `calls` say of each command, `{ dir, command, ended?,
 * over? }`: the seconds of its longest call that ended, and the longest
 * timeout a call of it reached.
 */
export function measured(calls) {
  const commands = new Map();
  for (const { dir, command, seconds, over } of calls) {
    const key = `${dir}\0${command}`;
    const seen = commands.get(key) || { dir, command };
    const part = over ? "over" : "ended";
    commands.set(key, { ...seen, [part]: Math.max(seen[part] ?? 0, seconds) });
  }
  return [...commands.values()];
}

/** What an entry of a row costs, in seconds: a measure, or the timeout its
 *  command ran past. */
const cost = (entry) => entry.seconds ?? entry.over;

/**
 * The entry of a command after a session, from the row's `entry` (null for
 * a command the row does not hold) and what the session `seen` of it
 * (`measured`): `entry` itself for no change, and null for a command the
 * row does not hold that takes less than `MIN_WHOLE_SECONDS`.
 *
 * A call that ended after longer than the entry holds raises the measure,
 * where the entry has none or one more than a quarter and two seconds below
 * (`apart`). A timeout the command reached that is longer than what the
 * entry holds takes the measure's place. Nothing lowers an entry.
 */
function revisedEntry(entry, seen) {
  let { seconds, over } = entry || {};
  const raised = seen.ended > (seconds ?? over ?? 0) && (seconds === undefined || apart(seen.ended, seconds));
  if (raised) [seconds, over] = [seen.ended, undefined];
  if (seen.over > (seconds ?? over ?? 0)) [seconds, over] = [undefined, seen.over];
  if (!((seconds ?? over) >= MIN_WHOLE_SECONDS)) return null;
  const same = entry && seconds === entry.seconds && over === entry.over;
  return same ? entry : { dir: seen.dir, command: seen.command, ...(over === undefined ? { seconds } : { over }) };
}

/**
 * The row's entries after a session, or null for no change. `seen` is what
 * the session measured (`measured`) and `entries` the row as the session
 * read it, with `gone` set on an entry whose folder or path this checkout
 * does not hold: another branch may hold it, so it stays. An entry the
 * session measured is revised (`revisedEntry`). A command the row does not
 * hold enters it where it takes `MIN_WHOLE_SECONDS`: into a free place of
 * the row's `MAX_COMMANDS`, else in the place of an entry that is gone, else
 * of the row's cheapest command where it costs over a quarter more.
 */
export function revised(seen, entries) {
  const of = (entry) => seen.find((one) => one.dir === entry.dir && one.command === entry.command);
  const next = entries.map((entry) => (of(entry) ? revisedEntry(entry, of(entry)) : entry));
  let changed = next.some((entry, at) => entry !== entries[at]);
  const rank = (entry) => (entry.gone ? 0 : cost(entry));
  for (const one of seen) {
    const fresh = entries.some((entry) => of(entry) === one) ? null : revisedEntry(null, one);
    if (!fresh) continue;
    const least = next.reduce((low, entry, at) => (low < 0 || rank(entry) < rank(next[low]) ? at : low), -1);
    if (next.length < MAX_COMMANDS) next.push(fresh);
    else if (cost(fresh) > rank(next[least]) * 1.25) next[least] = fresh;
    else continue;
    changed = true;
  }
  return changed ? next : null;
}

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim. It names the repository by the tag a session is told at its start,
 *  so recall in another repository of the namespace does not serve it as
 *  that repository's. */
export function claim(repo, entries) {
  const each = entries.map(({ dir, command, seconds, over }) => {
    const took = seconds === undefined ? `ran past a timeout of ${over} s` : `can take about ${seconds} s`;
    return `\`${command}\`${dir ? ` in ${dir}` : ""} ${took}`;
  });
  return `In the repository tagged repo:${repo}, shell commands that take a minute or more: ${each.join("; ")}.`;
}

const CLAIM = /^In the repository tagged repo:(\w+), shell commands that take a minute or more: (.+)\.$/;
const ENTRY = /^`([^`]+)`(?: in ([\w./@+-]+))? (can take about|ran past a timeout of) (\d{1,6}) s$/;

/** The entries a row's value claims of the repository whose id is `repo`,
 *  `{ dir, command, seconds | over }` each; null for a value that is not
 *  `claim`'s text: a folder that is no plain path under the checkout
 *  (`plainDir`), a cost under `MIN_WHOLE_SECONDS`, a command twice, or more
 *  than `MAX_COMMANDS`. An entry whose command is not its own name (`shape`),
 *  as one of a program this version does not time, is left out, and the
 *  next session that writes the row drops it. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" && value.length <= MAX_VALUE ? CLAIM.exec(value) : null;
  if (found?.[1] !== repo) return null;
  const all = [];
  for (const text of found[2].split("; ")) {
    const part = ENTRY.exec(text);
    const [dir, took] = [part?.[2] || "", Number(part?.[4])];
    if (!part || !plainDir(dir) || took < MIN_WHOLE_SECONDS) return null;
    if (shape(part[1].split(" "))?.command !== part[1]) continue;
    all.push({ dir, command: part[1], ...(part[3] === "can take about" ? { seconds: took } : { over: took }) });
  }
  const distinct = new Set(all.map((entry) => `${entry.dir}\0${entry.command}`));
  return all.length <= MAX_COMMANDS && distinct.size === all.length ? all : null;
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
export function renderCommand({ dir, command, seconds, over }) {
  const named = `\`${command}\`${dir ? ` in ${dir}` : ""}`;
  if (seconds === undefined) return `${named} ran past a shell call timeout of ${over * 1000} ms.`;
  const timeout = neededSeconds(seconds);
  const limit =
    timeout <= MAX_CALL_TIMEOUT_SECONDS
      ? `the default ${CALL_TIMEOUT_SECONDS * 1000} ms`
      : `the longest a call can ask for, ${MAX_CALL_TIMEOUT_SECONDS * 1000} ms`;
  const needs =
    timeout > CALL_TIMEOUT_SECONDS
      ? ` A call of it may need a timeout of about ${timeout * 1000} ms, more than ${limit}.`
      : "";
  return `${named} can take about ${seconds} s.${needs}`;
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`. */
export const commandsKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/command-cost/shell` : "");

/**
 * The line for a prompt of a session that is told (`conventionsOn` in
 * lib/test-report.mjs), in the checkout at `root`, or "": what the
 * repository's row says of the commands it hands (`handed`). It goes under
 * the command conventions lines, and the row is read and kept in the
 * session's state as theirs is (`heldRow` in lib/repo-row.mjs). A read of
 * the row drops the calls noted so far: they are another checkout's.
 */
export async function commandsLine(sessionId, root, scopeOf, options) {
  try {
    if (!conventionsOn()) return "";
    const parse = (repo, value) => ({ entries: parseClaim(repo, value) });
    const held = await heldRow(ROW, sessionId, root, scopeOf, commandsKey, parse, options);
    if (held?.fresh) removeFile(callsPath(sessionId));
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
 * read holds with a measure, in that command's folder and in the
 * foreground, and it has less than the command needs (`longer` in
 * lib/test-cost.mjs): one and a half times its measure. A command the row
 * holds only a timeout of has no known cost, and its call is left as it is.
 */
export function commandLimit(sessionId, input, cwd, env = process.env) {
  const held = readSessionState(ROW, sessionId);
  const found = held.row?.entries && !input.run_in_background ? commandOf(input.command) : null;
  if (!found) return 0;
  const dir = folder(held.root, cwd, found.dir);
  const entry = held.row.entries.find((one) => one.dir === dir && one.command === found.command);
  return entry?.seconds ? longer(neededSeconds(entry.seconds) * 1000, input, env) : 0;
}

/** The measures of `seen` whose folder and paths may be sent: each is one
 *  the HEAD of the checkout at `root` holds, a file or a folder, the paths
 *  from the command's own folder (one bounded `git ls-tree` for all of
 *  them, which lists a folder by its name, or by what it holds where a path
 *  below it is asked for too). A path of another checkout under the root,
 *  one git ignores and one no commit holds yet are not listed. A git call
 *  that fails keeps only the commands at the root with no path. */
function sendable(root, seen) {
  const pathsOf = ({ dir, command }) => [
    ...(dir ? [dir] : []),
    ...shape(command.split(" "))
      .paths.filter((word) => !WHOLE.has(word))
      .map((word) => path.posix.join(dir, word).replace(/\/$/, "")),
  ];
  const asked = [...new Set(seen.flatMap(pathsOf))];
  if (!asked.length) return seen;
  const listed = git(["ls-tree", "--name-only", "-z", "HEAD", "--", ...asked], root, {
    timeoutMs: 1000,
    raw: true,
  }).split("\0");
  const held = (file) => listed.some((name) => name === file || name.startsWith(`${file}/`));
  return seen.filter((one) => pathsOf(one).every(held));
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
    return redactSecrets(value) === value ? rowPost(held, value, "command-cost", programs) : null;
  } catch {
    return null;
  }
}

/** Remove the session's state. It goes with the session, whatever the
 *  session stores. */
export function endCommands(sessionId) {
  for (const file of [callsPath(sessionId), sessionStatePath(ROW, sessionId)]) removeFile(file);
}
