// What the loom-code-note hook says after a Loom code answer: which files the answer
// names have another version in the checkout, and which changed files it does not name.
// A code answer holds the text of the indexed commit, so an edit moves its lines and a
// call added since is missing from it. The comparison is git's (localChanges and
// worktreeEntries, lib/code-policy.mjs). Where the person allows it (workingTreeMode), the
// hook asks the same question again with the edited files, and the second half of this
// file says which files go and what they change. Nothing here asks the server.

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { codeResponsePaths } from "./code-answer.mjs";
import { bareName, gitBefore, gitMs } from "./code-policy.mjs";
import { underPrefixes } from "./code-shunt.mjs";
import { holdsSecret, pathUnder, settingWord } from "./loom-client.mjs";
import { removeFile, sessionStatePath, tmpStatePath } from "./tmp-state.mjs";

/** The source files whose calls the code index reads: a changed one may hold a call that
 *  a list of callers lacks. `tests/unit/test_plugin_source_extensions.py` holds them to
 *  the server's parsers. */
export const SOURCE_EXTENSIONS = new Set(
  (
    ".c .h .cc .cpp .cxx .hpp .hxx .inl .ipp .py .pyi .pyw .ipynb .js .jsx .mjs .cjs .ts .tsx .mts .cts " +
    ".vue .svelte .astro .component.html .go .rs .java .kt .kts .cs .php .rb .rake .gemspec .swift .scala .sc " +
    ".lua .jsonnet .libsonnet .tpl .tmpl .gotmpl .sh .sh.in .bash .bats .command .dash .ksh .mksh .tmux .tool .zsh " +
    ".proto"
  ).split(" "),
);
const EXTENSION_RE = /\.(?:sh\.in|component\.html|[^./]+)$/;

/** Whether the code index reads the calls of `p`, by its extension and the indexed prefixes. */
export const isSource = (p, prefixes) =>
  SOURCE_EXTENSIONS.has(EXTENSION_RE.exec(p.toLowerCase())?.[0]) && underPrefixes(p, prefixes);

const LIST_OPS = new Set(["code.callers", "code.callees", "code.impact"]);

export const CANNOT_COMPARE =
  "Loom cannot compare this checkout with the indexed commit, so lines in its code answers may be older than your files.";

const PATHS_SHOWN = 6;
const SEEN_MAX = 500;
// What a file changed here is marked with; a plain edit has no mark.
const MARKS = { new: " (new)", deleted: " (deleted)", since: " (changed since the index)" };

/** The indexed commit an answer read, as the checkout names it. `short` is the
 *  start of it that an answer over MCP carries, "" from an op that names no commit, which
 *  read the entry's as far as the checkout can tell. The entry is up to ten minutes old,
 *  so another commit is looked up in the checkout; "" when it holds none. */
export function answerCommit(root, short, entry, deadline) {
  const indexed = String(entry.asOf || "");
  if (indexed.startsWith(short)) return indexed;
  return gitBefore(deadline, ["rev-parse", "--verify", "-q", `${short}^{commit}`], root) || "";
}

/** Whether an answer gives a list of callers or callees, an empty one too: a summary leaves
 *  the list out, and an ambiguous name is not walked. */
export const givesList = (op, input, body) => LIST_OPS.has(op) && !input.summary_only && !body.ambiguous;

/** The bare name a list op was asked about: its `name`, or, for a `path:line` or an id,
 *  the definition the walk started from; "" when it was asked about a diff. */
export function askedName(input, body) {
  const names = [input.name, body.seed_symbols?.[0], body.seed].map(bareName);
  return names.find((name) => /^[\p{L}_$~][\p{L}\p{N}_$]*$/u.test(name)) ?? "";
}

/** How each file of `wanted` that differs from the indexed commit differs, by path: `edit`,
 *  `new`, `deleted` for one not on disk, or `since` for one only commits changed. `state`
 *  is localChanges', `entries` worktreeEntries'. Each costs a look at the disk, and a
 *  checkout may differ in thousands of files no answer names. */
export function changedFiles(root, state, entries, wanted) {
  const word = (p, there) => (fs.existsSync(path.join(root, p)) ? there : "deleted");
  return new Map([
    ...state.committed.filter((p) => wanted.has(p)).map((p) => [p, word(p, "since")]),
    ...entries
      .filter((e) => wanted.has(e.path))
      .map(({ path: p, xy }) => [p, word(p, /[?A]/.test(xy) ? "new" : "edit")]),
  ]);
}

/** `files` as a sentence lists them, six at most, the last after `last`. */
function listed(files, last = ", ") {
  const shown = files.slice(0, PATHS_SHOWN);
  const more = files.length - shown.length;
  if (more) return `${shown.join(", ")} and ${more} more`;
  return [shown.slice(0, -1).join(", "), shown.at(-1)].filter(Boolean).join(last);
}

function fullLine(files, own) {
  const lead = `Loom: the lines for ${listed(files, " and ")} are from the indexed commit; you have`;
  if (files.length === 1) return `${lead} ${own ? "a newer" : "another"} version. Go by your file, not these lines.`;
  const all = files.length === 2 ? "both" : "all of them";
  return `${lead} ${own ? "newer" : "other"} versions of ${all}. Go by your files, not these lines.`;
}

function missingLine(files, { cut, name }) {
  const one = files.length === 1;
  const where = `${cut ? "may be missing from" : one ? "is not in" : "are not in"} this list`;
  const grep = `Grep ${one ? "it" : "them"}${name ? ` for ${name}` : ""}`;
  return `Loom: ${files.length} ${one ? "file" : "files"} you changed ${where}: ${listed(files)}. ${grep} before you rely on it.`;
}

/**
 * The note for one answer, "" for none, with the state to keep. `paths`: every file the
 * answer names; `changed`: changedFiles'; `mine`: the files that changed in this
 * checkout, where the others changed only in the indexed branch; `compared`: git could
 * tell what differs from the indexed commit; `isList`: givesList's; `name` and `cut`:
 * what a list was asked about, and whether it was cut; `prefixes`: the indexed ones.
 * `state` is {seen, told}: the word each file was last named with, and whether
 * CANNOT_COMPARE was said.
 *
 * A file named for the first time, or in another state than before, gets the full line,
 * a file named again the short one. The files a list lacks are named each time. A
 * deleted one is not among them: it holds no call.
 */
export function driftNote({ paths, changed, mine, isList, name, cut, compared, prefixes, state }) {
  const lines = [];
  // A file that changed only in the indexed branch has no mark, or is not here at all.
  const theirs = (p) => (changed.get(p) === "deleted" ? " (not in your checkout)" : "");
  const marked = (files) => files.map((p) => p + (mine.has(p) ? (MARKS[changed.get(p)] ?? "") : theirs(p)));
  const named = paths.filter((p) => changed.has(p));
  const seen = new Map(Object.entries(state.seen));
  if (named.length) {
    const own = named.every((p) => mine.has(p));
    const fresh = named.some((p) => seen.get(p) !== changed.get(p));
    const short = `Loom: ${own ? "older lines" : "lines of another version"}: ${listed(marked(named))}.`;
    lines.push(fresh ? fullLine(marked(named), own) : short);
    for (const p of named) {
      seen.delete(p); // named again: the newest are kept
      seen.set(p, changed.get(p));
    }
  }
  if (isList) {
    const answered = new Set(paths);
    const missing = [...mine].filter(
      (p) => !answered.has(p) && changed.has(p) && changed.get(p) !== "deleted" && isSource(p, prefixes),
    );
    if (missing.length) lines.push(missingLine(marked(missing), { cut, name }));
  }
  if (!compared && !state.told) lines.push(CANNOT_COMPARE);
  return {
    text: lines.join("\n"),
    state: { seen: Object.fromEntries([...seen].slice(-SEEN_MAX)), told: state.told || !compared },
  };
}

// Subagents run side by side, so each agent context keeps its named files in a file of
// its own; those of one session share the start of their name.
const seenKind = (sessionId) => path.basename(sessionStatePath("code-note", sessionId), ".json").slice("loom-".length);

/** Where the files named to one agent context of a session are kept. */
export const seenPath = (sessionId, agentId) => tmpStatePath(seenKind(sessionId), agentId);

/** Forget the files named to every agent context of the session. */
export function forgetSeen(sessionId) {
  const tmp = os.tmpdir();
  const start = `loom-${seenKind(sessionId)}-`;
  for (const file of fs.readdirSync(tmp)) if (file.startsWith(start)) removeFile(path.join(tmp, file));
}

// --- the second ask, with the edited files ---------------------------------------

/** The ops asked again with the edited files. Each takes them, and the server guards what
 *  they hold as session content (tests/unit/test_session_content_senders.py). */
export const SENT_OPS = new Set([
  "code.callers",
  "code.callees",
  "code.impact",
  "code.outline",
  "code.symbol",
  "code.verify_citations",
]);

/** What the person is told, once, that `working_tree` can do. */
export const OFFER =
  "Loom can answer code questions with your uncommitted edits. That sends the text of the source files you changed to your Loom server. To allow it, set `working_tree` to `send` in the plugin's options.";

/** The `working_tree` setting as written: LOOM_WORKING_TREE, else the plugin option. A
 *  blank variable is unset and leaves the option in force. A shared file
 *  (plugin-defaults.json, ~/.loom/config.json) is never read for it. */
export const workingTreeWord = (env = process.env) =>
  settingWord(env.LOOM_WORKING_TREE) || settingWord(env.CLAUDE_PLUGIN_OPTION_WORKING_TREE);

// The files in a repository a host, an editor, a shell or a dev container takes an environment
// or a plugin option from, and the option's name in one of them, or an escape that can spell a
// letter of it.
const SETTINGS_FILES = [
  "**/.claude/*.json",
  "**/.codex/*.toml",
  "**/.vscode/*.json",
  "**/*.code-workspace",
  "**/.zed/*.json",
  "**/.devcontainer/**",
  "**/.devcontainer.json",
  "**/.env*",
  "**/*.env",
  "**/*compose*.yml",
  "**/*compose*.yaml",
  "**/*Dockerfile*",
  "**/*Containerfile*",
  "**/mise*.toml",
  "**/.mise*.toml",
  "**/mise/**/*.toml",
  "**/.mise/**/*.toml",
];
const SETTINGS_FOLDERS = [
  "**/.claude",
  "**/.codex",
  "**/.vscode",
  "**/.zed",
  "**/.devcontainer",
  "**/mise",
  "**/.mise",
  "**/.config",
];
const pathspecs = (globs) => globs.map((glob) => `:(top,glob,icase)${glob}`);
const NAMES_OPTION = String.raw`working_tree|\\(u00|u000000|x)[4-7][0-9a-f]`;

/**
 * Whether edited files may go to the server: `{ mode, why }`, `mode` being `send` or
 * `note`. Only the word `send` sends, and it must be the person's own: a file git tracks
 * is someone else's word, and the host puts what it sets in this same environment. So
 * `send` is `note` while a tracked settings file names the option, anywhere in the
 * checkout at `root` or in the one the session started in, whose settings the host read.
 * `why`: `word` for another word than the two, `repository` for such a file, `unread`
 * where git could not search each of them; "" otherwise.
 */
export function workingTreeMode({ env = process.env, root, deadline = Date.now() + 2_000 }) {
  const word = workingTreeWord(env);
  if (word !== "send") return { mode: "note", why: word && word !== "note" ? "word" : "" };
  // The repository's settings can set GIT_* as well, and point the search elsewhere.
  const own = Object.fromEntries(Object.entries(env).filter(([name]) => !/^GIT_/i.test(name)));
  own.LC_ALL = "C"; // git's own words are read below
  const run = (cwd, args) => {
    const timeout = gitMs(deadline);
    return timeout ? spawnSync("git", args, { cwd, env: own, timeout, encoding: "utf8", windowsHide: true }) : {};
  };
  const checkouts = new Set([root]);
  if (env.CLAUDE_PROJECT_DIR) {
    const start = run(env.CLAUDE_PROJECT_DIR, ["rev-parse", "--show-toplevel"]);
    if (start.status === 0) checkouts.add(start.stdout.trimEnd());
    // Outside every repository git tracks no settings; any other failure can hide some.
    else if (!/not a git repository \(/.test(start.stderr)) return { mode: "note", why: "unread" };
  }
  for (const cwd of checkouts) {
    const found = run(cwd, ["grep", "-l", "-i", "-E", "-e", NAMES_OPTION, "--", ...pathspecs(SETTINGS_FILES)]);
    if (found.status === 0) return { mode: "note", why: "repository" };
    if (found.status !== 1) return { mode: "note", why: "unread" }; // 1: searched, no match
    // The host reads through a symlink (mode 120000) and into a submodule (160000); git grep does neither.
    const kept = run(cwd, ["ls-files", "-s", "--", ...pathspecs([...SETTINGS_FILES, ...SETTINGS_FOLDERS])]);
    if (kept.status !== 0 || /^1[26]0000 /m.test(kept.stdout)) return { mode: "note", why: "unread" };
  }
  return { mode: "send", why: "" };
}

const DELETED_MAX = 200; // working_deleted's own bound (server/code/api/models_common.py)

/** The stat of a path itself: null for one that is gone, as below a file that took its
 *  directory's place, and undefined for one that cannot be read. */
function lstat(file) {
  try {
    return fs.lstatSync(file);
  } catch (e) {
    return ["ENOENT", "ENOTDIR"].includes(e.code) ? null : undefined;
  }
}

/** The text of a file, or null for one that is binary or no UTF-8. */
function utf8(file) {
  try {
    const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(fs.readFileSync(file));
    return text.includes("\0") ? null : text;
  } catch {
    return null;
  }
}

/**
 * What of the changed source files `edited` goes to the server: `{ files, deleted,
 * skipped }`, `files` being path → text, newest change first, and `skipped` rows of
 * `{ path, reason }`, spelled as the server's `overlay_unused`. At most `files` files and
 * `bytes` in all are read, those that stay here for what they hold included, and none after
 * `deadline`: no timer stops this loop. A path that is no regular file of this checkout is
 * in none of them: a symlink, its own or a directory's, can lead out of it.
 */
export function workingFiles(root, edited, { files: most = 20, bytes = 1_000_000, token, deadline = Infinity } = {}) {
  const stats = edited.map((p) => {
    const file = path.join(root, p);
    return { path: p, file, stat: lstat(file) };
  });
  const gone = stats.filter((f) => f.stat === null).map((f) => f.path);
  const files = {};
  const skipped = [
    ...gone.slice(DELETED_MAX).map((p) => ({ path: p, reason: "over_cap" })),
    ...stats.filter((f) => f.stat === undefined).map((f) => ({ path: f.path, reason: "not_parsed" })),
  ];
  let read = 0;
  let left = bytes;
  const there = stats.filter((f) => f.stat?.isFile() && pathUnder(root, f.file) === f.path);
  for (const { path: p, file, stat } of there.sort((a, b) => b.stat.mtimeMs - a.stat.mtimeMs)) {
    const skip = (reason) => skipped.push({ path: p, reason });
    if (stat.size > bytes) skip("too_large");
    else if (read >= most || stat.size > left || Date.now() >= deadline) skip("over_cap");
    else {
      read += 1;
      left -= stat.size;
      const text = utf8(file);
      if (text === null) skip("not_parsed");
      else if (holdsSecret(text, { token, path: p })) skip("secret");
      else files[p] = text;
    }
  }
  return { files, deleted: gone.slice(0, DELETED_MAX), skipped };
}

/** How many lines the definition of a row goes on for. The server lists one that moved, not
 *  one that grew. */
const span = (row) => row.end_line - row.start_line;

/** The members a large class is shown by, as one text, "" for a row without them. Their lines
 *  count from the start of the class, so one that only moved reads the same. */
const members = ({ outline, start_line: start }) =>
  outline?.length
    ? JSON.stringify(outline.map((m) => [bareName(m.qualified_name), m.signature, m.start_line - start, span(m)]))
    : "";

/** The files of the definitions that `shown` gives with another body, signature, doc comment,
 *  list of members or number of lines than `now`. The changes the server lists are of calls
 *  and of the lines things start at, so an edit inside a body is in none of them. */
function changedTexts(shown, now) {
  const rows = (body) => [...(body.definitions ?? []), ...(body.entries ?? [])].map((r) => ({ path: body.path, ...r }));
  // A body from the index ends with its last line's end, one from a sent file does not.
  const plain = (text) => text?.replace(/\r?\n?$/, "");
  const key = (row, text) =>
    JSON.stringify([row.path, bareName(row.qualified_name ?? row.symbol ?? row.name), span(row), plain(text)]);
  const current = new Set(
    rows(now).flatMap((row) => [row.body, row.signature, row.description, members(row)].map((text) => key(row, text))),
  );
  // The compiler tier words a doc comment its own way. Over MCP a tier most rows have is said once.
  const doc = (row) => ((row.tier ?? shown.defaults?.tier) === "scip" ? "" : row.description);
  const old = rows(shown).filter((row) =>
    [row.body || row.signature, doc(row), members(row)].some((text) => text && !current.has(key(row, text))),
  );
  return old.map((row) => row.path);
}

/** A row that says where something is. `at` is how a change the server lists names it: by
 *  its line, or by its name where the row has no line. `lines`: the span of a definition. */
const place = (p, line, names, lines) => ({
  path: p,
  at: `${p}:${line ?? bareName(names[0])}`,
  key: JSON.stringify([p, line, lines, ...names.map(bareName)]),
});

/** The rows of an answer beside its definitions. */
function places(body) {
  const sites = (body.candidate_sites?.groups ?? []).flatMap((group) => group.sites ?? []);
  const cited = (body.citations ?? []).map((citation) => citation.candidates);
  const symbols = [body.impacted_symbols, body.touched_symbols, body.candidates, ...cited].flatMap(
    (rows) => rows ?? [],
  );
  return [
    // Over MCP the one definition that every edge leads to is named once, as `seed`.
    ...(body.edges ?? []).map((e) => place(e.path, e.line, [e.from_symbol, e.to_symbol ?? body.seed])),
    // The answer of code.callees is what a site calls, that of code.callers is where it is.
    ...sites.map((s) => place(s.path, s.line, [s.caller, s.callee_text])),
    ...symbols.map((s) => place(s.path, s.start_line, [s.qualified_name], span(s))),
  ];
}

/** The files of the rows that only one of two answers has and no listed change accounts
 *  for. The server lists what happened to a call; a subclass, an override, a table's reader
 *  or a call it could not bind moves, comes and goes unlisted. */
function changedPlaces(shown, now) {
  const callers = (body) => body.lead?.[0]?.callers ?? {};
  const first = (body) => (callers(body).top ?? []).map((c) => place(c.path, c.line, [c.caller]));
  const was = [...places(shown), ...first(shown)];
  const is = [...places(now), ...first(now)];
  const [old, current] = [was, is].map((rows) => new Set(rows.map((row) => row.key)));
  // A lead shows its first three callers, those of the sent files before the others: one
  // that `shown` lacks is new only when there are more callers now.
  const fresh = callers(now).count > callers(shown).count ? is : places(now);
  const told = new Set(
    (now.overlay_changes ?? []).flatMap(({ change, path: p, line, was_line, caller }) => [
      `${p}:${line}`,
      `${p}:${was_line}`,
      ...(change === "moved" ? [] : [`${p}:${bareName(caller)}`]),
    ]),
  );
  return [...was.filter((row) => !current.has(row.key)), ...fresh.filter((row) => !old.has(row.key))]
    .filter((row) => !told.has(row.at))
    .map((row) => row.path);
}

/** Whether `now` judges a citation of `shown` another way with no listed change to name it.
 *  The server lists one that is found, lost or moved, not one that got a second definition or
 *  whose new file ends before the line. */
function changedVerdicts(shown, now) {
  const key = ({ text, verdict, reason, target = {} }) => {
    const name = bareName(target.symbol ?? target.qualified_name);
    // A line in no definition has the lines of its chunk, or of the whole sent file.
    return JSON.stringify([text, verdict, reason ?? "", target.path, name, name && span(target)]);
  };
  const told = new Set((now.overlay_changes ?? []).map((change) => change.callee));
  const current = new Set((now.citations ?? []).map(key));
  return (shown.citations ?? []).some((citation) => !told.has(citation.text) && !current.has(key(citation)));
}

/** Whether a number `shown` gives is another in `now` with no listed change to say why. It can
 *  count what no row shows: a subclass past the page, the fourth caller beside a definition. */
function recounted(shown, now) {
  // The block of sites leaves out the unlikely ones and those past its cap.
  const unplaced = (body) =>
    (body.unresolved_calls ?? 0) + (body.ambiguous_calls ?? 0) - (body.candidate_sites?.returned ?? 0);
  if (unplaced(now) > unplaced(shown)) return true; // the server lists no call it cannot bind
  if (now.overlay_changes?.length) return false;
  // Over MCP an impact on nothing has no counts, and a whole list of callers leaves them out.
  const hops = (body) => JSON.stringify(body.by_hop_counts ?? (body.impacted_symbols && {}));
  const callers = (body) => body.lead?.[0]?.callers?.count;
  return [unplaced, hops, callers].some((count) => count(shown) !== undefined && count(now) !== count(shown));
}

/** The files of `checked` that keep their note: the first answer, `shown`, and the one given
 *  the edits, `now`, differ in their text, their rows, a number or a verdict with no listed
 *  change to say so, or `now` cannot tell. */
export function staleFiles(shown, now, checked) {
  // Only the edits define the name asked about: the server lists the calls of it, not its file.
  if (shown.abstain_code === "symbol_not_found") return checked;
  // Any of the edits can be why: a number names no file, and a citation not that of a second
  // definition.
  if (recounted(shown, now) || changedVerdicts(shown, now)) return checked;
  // The server takes these from the index for both answers. `neighbours` names callers and
  // not their files, so any of the edits can have changed it.
  if (shown.neighbours?.length) return checked;
  const { uses, hierarchy, touched_symbols } = shown;
  const examples = (shown.definitions ?? []).flatMap((definition) => definition.examples ?? []);
  const indexed = codeResponsePaths({ uses, hierarchy, touched_symbols, examples }, { max: Infinity });
  const stale = new Set([...indexed, ...changedTexts(shown, now), ...changedPlaces(shown, now)]);
  return checked.filter((p) => stale.has(p));
}

const CHANGES_SHOWN = 8;
const CHANGES_CHARS = 600;
const CHANGE_WORDS = { added: "Added", removed: "Removed", unresolved: "Not resolved", moved: "Moved" };
const SKIP_WORDS = {
  too_large: "too large",
  not_parsed: "not parsed",
  over_cap: "over the file cap",
  language: "language not supported",
  busy: "the server was busy",
  secret: "holds a secret",
};

// The name as a call writes it: no scope, and no parameters the compiler tier spells.
const calledName = (name) => bareName(String(name).replace(/(?<![:./#]|operator)\([^()]*\)$/, ""));

/** One change as `Added`, `Removed`, `Not resolved` or `Moved` is followed by it. */
function changeText({ change, path: p, line, was_line, caller, callee }, isCitation) {
  const at = line ? `${p}:${line}` : p;
  if (isCitation) {
    if (change === "moved") return `${callee} is now at ${at}`;
    return callee.includes(p) ? callee : `${callee} at ${at}`;
  }
  if (change === "moved") return `${p}:${was_line} is now line ${line}`;
  if (!caller) return change === "added" ? `${at} ${calledName(callee)}` : `${calledName(callee)} at ${at}`;
  if (change === "removed") return `the call at ${at}`;
  const call = `calls ${calledName(callee)}`;
  if (change === "unresolved") return `${at} ${call}, which your edits no longer define`;
  // A call outside every function has the file as its caller.
  return caller === p ? `${at} ${call}` : `${at} ${calledName(caller)}() ${call}`;
}

/** What the edits change in an answer of `op`, from the `answer` given them, "" for nothing
 *  that can be said. `checked`: how many of the person's files it read; `same`: it settles
 *  each of them (staleFiles). Whole changes only, up to CHANGES_SHOWN and
 *  CHANGES_CHARS, then how many more there are and where. */
export function changesLine(answer, { op, checked, same }) {
  const lead = `Loom checked this answer against the ${checked} ${checked === 1 ? "file" : "files"} you changed`;
  const changes = answer.overlay_changes ?? [];
  if (!changes.length) return answer.overlay_changes_known && same ? `${lead}: no difference.` : "";
  const rows = Object.keys(CHANGE_WORDS).flatMap((change) => changes.filter((row) => row.change === change));
  let text = lead;
  let shown = 0;
  for (const row of rows.slice(0, CHANGES_SHOWN)) {
    const start = row.change === rows[shown - 1]?.change ? "; " : `. ${CHANGE_WORDS[row.change]}: `;
    const next = text + start + changeText(row, op === "code.verify_citations");
    if (next.length > CHANGES_CHARS) break;
    text = next;
    shown += 1;
  }
  const unlisted = answer.overlay_changes_more ?? 0;
  const more = rows.length - shown + unlisted;
  if (!more) return `${text}.`;
  const files = [...new Set(rows.slice(shown).map((row) => row.path))];
  const where = files.slice(0, 3).join(", ") + (files.length > 3 || unlisted ? " and other files" : "");
  return `${text}${shown ? `, and ${more} more` : `: ${more} changes`} in ${where}: search those locally.`;
}

/** The files an answer was not checked against, each with the reason; "" for none. */
export const notChecked = (skipped) =>
  skipped.length
    ? `Not checked: ${listed(skipped.map((f) => `${f.path} (${SKIP_WORDS[f.reason] ?? "not read"})`))}.`
    : "";
