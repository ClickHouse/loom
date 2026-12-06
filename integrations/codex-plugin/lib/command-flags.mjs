// The command conventions of a repository: a flag that sessions add to a
// command of a program after they have run that command without it, told to a
// later session before its first run of the program. A session that does not
// know the convention runs the command, reads a result it cannot use, and
// runs it again with the flag.
//
// It is counted from the session's shell commands, with no model call. The
// launcher (hooks/loom-record.mjs) notes the runs of each shell command in the
// session's private state (`noteRuns`), from the prompt that read the
// repository's row on. hooks/loom-prompt-pack.mjs reads that one memory row
// by its key beside a bug report's search and prints a line for at most two
// of its pairs under the pointers (`flagsLine`). At the session's end
// hooks/loom-session-memory.mjs hands the row with the session's counts to
// the flusher (`flagsPost`) and removes the session's state (`endFlags`).
//
// The reader refuses a shape it does not know: a missed convention costs
// nothing, and a wrong line is read by every later session.
//
// A call is not read (`runs`) where it holds a backquote, `$(` or `$'`
// outside single quotes, a backslash outside quotes or before a double quote
// inside them, a quote left open, a parenthesis or a brace outside quotes, a
// simple command that starts with a shell keyword, or a here-document whose
// word is not a plain one or whose body has no end line. A here-document's
// body and a comment are left out.
//
// A run is a simple command of the call, cut at `;`, `&&`, `||`, `|` and line
// ends, that is no later stage of a pipeline, holds no `&`, `<` or `>`
// outside quotes but for a redirect between descriptors or to the null
// device, and has 24 words at most. After a `cd` to one plain path the runs
// are that folder's (`dir`); after any other `cd`, a `pushd` or a `popd` the
// rest of the call is not read.
//
// The program is the first word after the variable assignments: a bare name,
// or the module of `python -m` or `pypy -m`, where the interpreter is named
// by its bare name and `-m` is its first word. A path is no program, so a
// script never is. A program of `OTHER_COMMAND`, of `OUTSIDE` or of
// `READ_PROGRAMS` is no run.
//
// A flag is a word of the run that is two dashes and lower-case words joined
// by dashes, 40 characters at most, and stands before the run's first bare
// word (one that starts with no dash and holds no dot and no slash) and
// before a lone `--`. A bare word can be a subcommand or the command a
// wrapper runs, and the flags after it are that one's. A flag written with
// its value (`--name=value`) and a short flag are not flags. A flag whose
// word holds one of `REFUSED` is never counted.
//
// The state holds, for each program, a hash of each run's words and, for each
// of its flags, a hash of the words without the flag: no other text of a
// command. What leaves the machine is the program's name, three counts and,
// for a pair the row hands, the flag's word (a hash of it before), under the
// repository's id.

import crypto from "node:crypto";
import path from "node:path";

import { hookClient, pathUnder, postBounded, redactSecrets } from "./loom-client.mjs";
import {
  LIST_SEPARATORS,
  NO_FILE_REDIRECT,
  READ_PROGRAMS,
  splitOutsideQuotes,
  unquotedText,
} from "./shell-command.mjs";
import { seenReport, testReportOn } from "./test-report.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";

/** The words of `lines`, each a list of words with a space between them. */
const wordList = (...lines) => lines.join(" ").split(" ");

// A call that holds a command starting with one of these is not read: the
// commands of a loop, a condition or a function are not the call's own runs.
const KEYWORDS = new Set(wordList("if then else elif fi for while until do done case esac select function"));
// A word that starts another command, an interpreter given a script, and a
// module that runs one: the flags after it are not its own.
const OTHER_COMMAND = new Set(
  wordList(
    "time env exec command nohup nice timeout gtimeout xargs eval watch sudo doas su bash sh zsh",
    "uv poetry pipx npx pdm hatch pipenv bunx stdbuf strace ltrace parallel",
    "node deno bun tsx ts-node ruby perl php lua java",
    "cProfile profile pdb trace timeit runpy",
  ),
);
// A program that acts outside the checkout, or runs what a file of recipes names.
const OUTSIDE = new Set(
  wordList(
    "git gh hg svn rm rmdir mv dd shred truncate chmod chown kill pkill killall ssh scp rsync",
    "docker docker-compose podman kubectl helm terraform pulumi ansible ansible-playbook aws gcloud az",
    "vercel netlify heroku fly flyctl firebase serverless systemctl service launchctl curl wget",
    "pip pip3 npm pnpm yarn conda brew apt apt-get twine",
    "psql mysql sqlite3 mongosh redis-cli dropdb createdb pg_dump pg_restore prisma dbt alembic django-admin",
    "make just rake",
  ),
);
// What the word of a refused flag holds: it forces or confirms, destroys or
// rewrites, skips or weakens a check, reaches outside the checkout, waits for
// a person, or only prints what the program is.
const REFUSED = wordList(
  "force yes confirm accept approve assume input interactive",
  "hard delete remove purge prune destroy overwrite reset clear clean clobber wipe erase drop zero",
  "update fix write place correct regen refresh apply noqa",
  "skip ignore verify check strict unsafe insecure allow disable bypass danger",
  "exit fail never warn quiet silent fast notest cov sandbox privileged trust",
  "install upgrade prod deploy publish push upload release remote global",
  "pdb watch serve daemon follow open edit",
  "help version verbose debug trace usage",
);

const PROGRAM = /^[A-Za-z_][\w.+-]{0,39}$/;
const FLAG = /^--[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;
const MAX_FLAG = 40;
const ASSIGNMENT = /^[A-Za-z_]\w*=/;
const INTERPRETER = /^(?:python|pypy)(?:\d(?:\.\d+)?)?$/;
// The opener of a here-document, with what follows it; `<<<` opens none.
const OPENER = /(?<!<)<<(?!<)(-?)[ \t]*([^\s;&|<>()]*)/g;
// The word of a here-document this reads, without its quotes.
const BODY_WORD = /^[A-Za-z_][\w.-]*$/;
// The one operand of a `cd` whose folder is read.
const PLAIN_PATH = /^[\w./][\w./+@-]*$/;
const MAX_CALL = 64 * 1024;
const MAX_WORDS = 24;
// The programs a session's state holds, and the runs of each.
const MAX_PROGRAMS = 32;
const MAX_RUNS = 48;
// The pairs a row holds, and the lines a prompt gets.
const MAX_PAIRS = 8;
const MAX_LINES = 2;
// A pair is handed from this many sessions that converged on it.
const MIN_CONVERGED = 3;
const MAX_COUNT = 999999;
const MAX_VALUE = 4096;

// The session's runs: `{ programs, unsure }`, each program's runs in order as
// `[hash of the words, { flag: hash of the words without it }]`. `unsure`
// marks a session whose first run of a program may not be among them: it
// stores nothing.
const RUNS = "command-flags";
// The repository's row as the session read it, in the checkout at `root`:
// `{ read, root, repo, asked, row }`, with the repository's id and the
// identity the read named, which the session's end writes to. `row` is null
// for a miss, and its `pairs` are null for a value that is not `claim`'s text.
const ROW = "command-flags-row";

/** Whether runs of `program` are counted. */
const counted = (program) =>
  PROGRAM.test(program) && !OTHER_COMMAND.has(program) && !OUTSIDE.has(program) && !READ_PROGRAMS.has(program);

/** Whether `word` is a flag that is counted. */
const countedFlag = (word) =>
  FLAG.test(word) && word.length <= MAX_FLAG && !REFUSED.some((part) => word.includes(part));

/** Whether `word` is a bare word: a subcommand, or the command a wrapper runs. */
const bare = (word) => !word.startsWith("-") && !word.includes(".") && !word.includes("/");

/** `text` without the lines of its here-document bodies, up to the line that
 *  is the body's word (after its leading tabs for `<<-`); null where a word
 *  is not a plain one, alone or in one pair of quotes, or a body has no such
 *  line. Quotes around an opener are not read. */
function withoutBodies(text) {
  const lines = text.split("\n");
  const kept = [];
  for (let i = 0; i < lines.length; i++) {
    kept.push(lines[i]);
    for (const found of lines[i].matchAll(OPENER)) {
      const raw = found[2];
      const quoted = raw.length > 2 && raw[0] === raw.at(-1) && (raw[0] === "'" || raw[0] === '"');
      const word = quoted ? raw.slice(1, -1) : raw;
      if (!BODY_WORD.test(word)) return null;
      do i += 1;
      while (i < lines.length && (found[1] ? lines[i].replace(/^\t+/, "") : lines[i]) !== word);
      if (i === lines.length) return null;
    }
  }
  return kept.join("\n");
}

/** `text` without its comments: from a `#` that starts a word outside quotes
 *  to the line's end. A call whose quotes this misreads holds a backslash,
 *  and is not read. */
function withoutComments(text) {
  let out = "";
  let quote = "";
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quote) quote = ch === quote ? "" : quote;
    else if (ch === "'" || ch === '"') quote = ch;
    else if (ch === "#" && (!i || " \t\n;&|".includes(text[i - 1]))) {
      while (i < text.length && text[i] !== "\n") i += 1;
      if (i === text.length) break;
    }
    out += text[i];
  }
  return out;
}

/** The simple commands of `text`, a shell call without its here-document
 *  bodies and comments: the words of each one's first stage and whether it is
 *  `read`; null for a call that is not read. */
function simpleCommands(text) {
  const open = unquotedText(text);
  if (open === null || /[(){}]/.test(open)) return null;
  return splitOutsideQuotes(text, LIST_SEPARATORS).map((part) => {
    const stage = splitOutsideQuotes(part, ["|"])[0];
    const words = splitOutsideQuotes(stage, [" ", "\t"])
      .filter(Boolean)
      .map((word) => word.replaceAll("'", "").replaceAll('"', ""));
    return { words, read: !/[&<>]/.test(unquotedText(stage) ?? "<") };
  });
}

/** The run of the words of one simple command from its program on,
 *  `{ program, words, flags }` with the words after the program and its
 *  distinct flags; null for none. */
function runOf(all) {
  if (!all.length || all.length > MAX_WORDS) return null;
  let [program, ...words] = all;
  if (INTERPRETER.test(program)) {
    if (words[0] !== "-m" || !words[1]) return null;
    [program, words] = [words[1], words.slice(2)];
  }
  if (!counted(program)) return null;
  const end = words.findIndex((word) => word === "--" || bare(word));
  const flags = (end < 0 ? words : words.slice(0, end)).filter(countedFlag);
  return { program, words, flags: [...new Set(flags)] };
}

/** The runs of the shell call `command`, in order (the rules are above). A
 *  run after a `cd` names the folder it changed to as `dir`, as the call
 *  wrote it. */
export function runs(command) {
  const joined = String(command || "").replace(/\\\n/g, "");
  const text = joined.length <= MAX_CALL ? withoutBodies(joined) : null;
  const commands = text === null ? null : simpleCommands(withoutComments(text.replace(NO_FILE_REDIRECT, " ")));
  const found = [];
  let dir = "";
  for (const { words, read } of commands || []) {
    const all = words.slice(
      Math.max(
        0,
        words.findIndex((word) => !ASSIGNMENT.test(word)),
      ),
    );
    if (KEYWORDS.has(all[0])) return [];
    if (["cd", "pushd", "popd"].includes(all[0])) {
      // The folder of what follows is known only after a `cd` to one plain path.
      if (all[0] !== "cd" || !read || all.length !== 2 || !PLAIN_PATH.test(all[1])) break;
      dir = path.isAbsolute(all[1]) ? all[1] : path.join(dir, all[1]);
      continue;
    }
    const run = read ? runOf(all) : null;
    if (run) found.push(dir ? { ...run, dir } : run);
  }
  return found;
}

/** What two runs are compared by: a hash of their words. */
const digest = (words) => crypto.createHash("sha1").update(words.join("\0")).digest("hex").slice(0, 12);

/** What a row holds in place of the word of `flag` of `program` until it
 *  hands the pair. */
const hidden = (program, flag) => `flag:${digest([program, flag])}`;
const HIDDEN = /^flag:[0-9a-f]{12}$/;

/** `state` with the runs `found` (`runs`) added: a program's first `MAX_RUNS`
 *  runs and the first `MAX_PROGRAMS` programs are kept. */
export function noted(state, found) {
  if (!found.length) return state;
  const programs = { ...state.programs };
  for (const { program, words, flags } of found) {
    const history = programs[program] || [];
    const full = history.length >= MAX_RUNS || (!history.length && Object.keys(programs).length >= MAX_PROGRAMS);
    if (full) continue;
    const less = Object.fromEntries(flags.map((flag) => [flag, digest(words.filter((word) => word !== flag))]));
    programs[program] = [...history, flags.length ? [digest(words), less] : [digest(words)]];
  }
  return { ...state, programs };
}

/**
 * Note the runs of the shell command `command`, run in `cwd`, in the state of
 * a session whose prompt has read the repository's row. A run is noted where
 * its folder, `cwd` or the one a `cd` of the call changed to, is in that
 * row's checkout: a run in another folder is another repository's. A session
 * that runs a counted program before a prompt read the row is marked
 * `unsure`, and notes nothing after: its first run of a program is unknown.
 * A command with no run reads and writes no state. Two commands whose hooks
 * run at the same time can lose the runs of one.
 */
export function noteRuns(sessionId, command, cwd) {
  try {
    const found = runs(command);
    if (!found.length) return;
    const state = readSessionState(RUNS, sessionId);
    if (state.unsure) return;
    const held = readSessionState(ROW, sessionId);
    if (!held.read) {
      writeSessionState(RUNS, sessionId, { unsure: true });
      return;
    }
    const inside = found.filter(
      (run) => pathUnder(held.root, path.resolve(cwd || process.cwd(), run.dir || "")) !== null,
    );
    if (inside.length) writeSessionState(RUNS, sessionId, noted(state, inside));
  } catch {
    /* nothing noted */
  }
}

/** Mark a session that is resumed `unsure`: it knows what its earlier part
 *  learned, so its first run from here on is no first run. */
export function resumeFlags(sessionId) {
  writeSessionState(RUNS, sessionId, { unsure: true });
}

/**
 * What the session's runs say of each program it ran, `{ program: { flag:
 * "first" | "converged" } }`. A flag is `first` when the session's first run
 * of the program carries it. It has `converged` when it is not, a run that
 * carries it has an earlier run without it whose words are the same but for
 * the flag's word, and from the first run that carries it more than half of
 * the session's runs of the program carry it. A flag followed by its value
 * converges only where an earlier run held that value as a word of its own:
 * the run without the flag's word still holds the value.
 */
export function sessionCounts(state) {
  const counts = {};
  for (const [program, history] of Object.entries(state.programs || {})) {
    const seen = {};
    for (const flag of new Set(history.flatMap((run) => Object.keys(run[1] || {})))) {
      const has = history.map((run) => Object.hasOwn(run[1] || {}, flag));
      const from = has.indexOf(true);
      const kept = has.slice(from).filter(Boolean).length * 2 > has.length - from;
      const added = history.some(
        (run, j) => has[j] && history.slice(0, j).some((earlier, i) => !has[i] && earlier[0] === run[1][flag]),
      );
      if (from === 0) seen[flag] = "first";
      else if (kept && added) seen[flag] = "converged";
    }
    counts[program] = seen;
  }
  return counts;
}

/** The pairs of a row a prompt is handed: the row names the flag's word,
 *  `MIN_CONVERGED` sessions or more converged, more of them than had the flag
 *  on their first run, and at least a tenth of the sessions that ran the
 *  program. At most `MAX_LINES`, the ones with the most converged sessions,
 *  in the row's order among equals. */
export function handed(pairs) {
  return pairs
    .filter(
      (pair) =>
        countedFlag(pair.flag) &&
        pair.converged >= MIN_CONVERGED &&
        pair.converged > pair.first &&
        pair.converged * 10 >= pair.ran,
    )
    .sort((a, b) => b.converged - a.converged)
    .slice(0, MAX_LINES);
}

/**
 * The row's pairs after a session, or null for no change. `counts` is
 * `sessionCounts` of the session and `pairs` the row as the session read it.
 *
 * A pair the session was handed (`handed`) keeps its counts: the session
 * starts with the flag because it was told to, which would read as a flag on
 * the first run and end the line. Any other pair whose program the session
 * ran counts one more session that ran it, and one more that converged or had
 * the flag on its first run; a pair the row names by a hash is the session's
 * flag with that hash. A pair the row does not hold enters it with the
 * session that converged on it, so its counts start there. A row of
 * `MAX_PAIRS` gives such a pair the place of the pair one session converged
 * on whose program the most sessions ran, and takes none where it has no
 * pair of one session.
 */
export function revised(counts, pairs) {
  const told = handed(pairs);
  const add = (n, one) => Math.min(MAX_COUNT, n + (one ? 1 : 0));
  let changed = false;
  const next = pairs.map((pair) => {
    const seen = counts[pair.program];
    if (!seen || told.includes(pair)) return pair;
    changed = true;
    const flag = Object.keys(seen).find((word) => hidden(pair.program, word) === pair.flag) || pair.flag;
    return {
      ...pair,
      flag,
      converged: add(pair.converged, seen[flag] === "converged"),
      first: add(pair.first, seen[flag] === "first"),
      ran: add(pair.ran, true),
    };
  });
  const held = (program, flag) =>
    pairs.some((pair) => pair.program === program && [flag, hidden(program, flag)].includes(pair.flag));
  // The place a full row gives a new pair, -1 for none.
  const place = () =>
    next.reduce(
      (top, pair, at) =>
        pair.converged === 1 && held(pair.program, pair.flag) && (top < 0 || pair.ran > next[top].ran) ? at : top,
      -1,
    );
  for (const [program, seen] of Object.entries(counts)) {
    for (const flag of Object.keys(seen)) {
      if (seen[flag] !== "converged" || held(program, flag)) continue;
      const at = next.length < MAX_PAIRS ? next.length : place();
      if (at < 0) continue;
      next[at] = { program, flag, converged: 1, first: 0, ran: 1 };
      changed = true;
    }
  }
  return changed ? next : null;
}

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim of its pairs' counts. It names the repository by the tag a session
 *  is told at its start, so recall in another repository of the namespace
 *  does not serve it as that repository's. It names a flag by its word only
 *  for the pairs it hands (`handed`) and by a hash for the others, so recall
 *  of the row tells no session a flag the line would not. */
export function claim(repo, pairs) {
  const told = handed(pairs);
  const each = pairs.map((pair) => {
    const { program, converged, first, ran } = pair;
    const flag = told.includes(pair) || HIDDEN.test(pair.flag) ? pair.flag : hidden(program, pair.flag);
    return `${program} ${flag} in ${converged} of ${ran} sessions that ran ${program}, on the first run in ${first}`;
  });
  return `In the repository tagged repo:${repo}, flags that sessions added to a command they had already run: ${each.join("; ")}.`;
}

const CLAIM =
  /^In the repository tagged repo:(\w+), flags that sessions added to a command they had already run: (.+)\.$/;
const PAIR = /^(\S+) (\S+) in (\d{1,6}) of (\d{1,6}) sessions that ran (\S+), on the first run in (\d{1,6})$/;

/** The pairs a row's value claims of the repository whose id is `repo`,
 *  `{ program, flag, converged, first, ran }` each, with a hash as the `flag`
 *  of a pair the row does not hand; null for a value that is not `claim`'s
 *  text of counted programs and flags, with counts sessions can give. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" && value.length <= MAX_VALUE ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo) return null;
  const pairs = found[2].split("; ").map((text) => {
    const part = PAIR.exec(text);
    if (!part || part[1] !== part[5] || !counted(part[1])) return null;
    if (!countedFlag(part[2]) && !HIDDEN.test(part[2])) return null;
    const [converged, ran, first] = [part[3], part[4], part[6]].map(Number);
    return converged >= 1 && converged + first <= ran
      ? { program: part[1], flag: part[2], converged, first, ran }
      : null;
  });
  if (pairs.length > MAX_PAIRS || pairs.includes(null)) return null;
  const told = handed(pairs);
  const named = (pair) => (HIDDEN.test(pair.flag) ? pair.flag : hidden(pair.program, pair.flag));
  const distinct = new Set(pairs.map((pair) => `${pair.program} ${named(pair)}`));
  return distinct.size === pairs.length && pairs.every((pair) => HIDDEN.test(pair.flag) || told.includes(pair))
    ? pairs
    : null;
}

/** The line a prompt carries for one pair. It is made of the pair's parts
 *  and never of the stored text, so a row written by another hand adds no
 *  sentence. A pair's counts start at the first session that converged on
 *  it, and the line says so. */
export function renderFlag({ program, flag, converged, first, ran }) {
  const started =
    first === 0
      ? `none had the flag on its first ${program} run`
      : `${first} had the flag on ${first === 1 ? "its" : "their"} first ${program} run`;
  return (
    "Command conventions in this repository (counted in earlier sessions, from the first that added the flag): " +
    `of the ${ran} sessions that ran ${program}, ` +
    `${converged} first ran it without ${flag} and then added that flag to a ${program} command they had already run; ` +
    `${started}.`
  );
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`. */
export const flagsKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/command-flags/shell` : "");

/** The identity a read of the row of `scope` names. The read finds another
 *  agent's row too, and a write to a row names the agent that wrote it. */
const identity = (scope) => ({
  org: scope.org,
  namespace: scope.namespace,
  agent: scope.agent,
  memory_key: flagsKey(scope),
});

/**
 * The lines for a prompt of a session that has the test report, in the
 * checkout at `root`, or "": one for each pair the repository's row hands
 * (`handed`). They go where the test cost line goes. The row is read with
 * `memory.get` by key (bounded by `options.timeoutMs`) and kept in the
 * session's state, a miss too, as the test cost row is (lib/test-cost.mjs): a
 * later prompt in the checkout sends no read. An answer that does not come
 * and an error give no line, and a later prompt asks again. A session that
 * reads the row of a second checkout is marked `unsure`: the runs it noted
 * are the first checkout's. The mark of a session that is `unsure` is
 * written again after the row.
 */
export async function flagsLine(sessionId, root, scopeOf, options) {
  try {
    if (!testReportOn() || !seenReport(sessionId)) return "";
    let held = readSessionState(ROW, sessionId);
    if (!held.read || held.root !== root) {
      const scope = scopeOf();
      if (!flagsKey(scope)) return "";
      const asked = identity(scope);
      const res = await postBounded("memory.get", { ...asked, fields: ["value", "content_sha256", "agent"] }, options);
      if (!res) return "";
      const unsure = held.read || readSessionState(RUNS, sessionId).unsure;
      const repo = scope.repo.id;
      const found = { sha: String(res.content_sha256 || ""), agent: String(res.agent || "") };
      held = {
        read: true,
        root,
        repo,
        asked,
        row: res.found ? { pairs: parseClaim(repo, res.value), ...found } : null,
      };
      writeSessionState(ROW, sessionId, held);
      // After the row: the day-old sweep then removes the mark no sooner than the row.
      if (unsure) writeSessionState(RUNS, sessionId, { unsure: true });
    }
    return handed(held.row?.pairs || [])
      .map(renderFlag)
      .join("\n");
  } catch {
    return "";
  }
}

/**
 * The flusher's post that stores the row with the session's counts, or null:
 * one `memory.set` where `revised` changes the row the session read, a miss
 * included. It is a revision of the row as read (`if_match_sha256`, under the
 * row's agent), else a first row (`absent`): a row another session wrote
 * since refuses it, and the session's counts are dropped. A row whose value
 * is not `claim`'s text is left as it is. The write names the key and the
 * repository of the read, from the session's state. The value names no file
 * to the server (`files: []`), its class says a tool counted it, and it is
 * sent only where the secret redaction leaves it as it is.
 */
export function flagsPost(sessionId) {
  try {
    const state = readSessionState(RUNS, sessionId);
    const held = readSessionState(ROW, sessionId);
    if (state.unsure || !state.programs || !held.read || (held.row && !held.row.pairs)) return null;
    const next = revised(sessionCounts(state), held.row?.pairs || []);
    const value = next ? claim(held.repo, next) : "";
    if (!value || redactSecrets(value) !== value) return null;
    const body = {
      ...held.asked,
      agent: held.row?.agent || held.asked.agent,
      value,
      tags: [`repo:${held.repo}`, `source:${hookClient()}`, "command-flags"],
      files: [],
      source_class: "external",
      if_match_sha256: held.row?.sha || "absent",
    };
    return { op: "memory.set", body };
  } catch {
    return null;
  }
}

/** Remove the session's state. It goes with the session, whatever the
 *  session stores: a session that is resumed is marked at its start
 *  (`resumeFlags`). */
export function endFlags(sessionId) {
  for (const kind of [RUNS, ROW]) removeFile(sessionStatePath(kind, sessionId));
}
