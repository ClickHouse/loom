// What the loom-code-note hook says after a Loom code answer: which files the answer
// names have another version in the checkout, and which changed files it does not name.
// A code answer holds the text of the indexed commit, so an edit moves its lines and a
// call added since is missing from it. The comparison is git's (localChanges and
// worktreeEntries, lib/code-policy.mjs); nothing here asks the server.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { bareName, gitBefore } from "./code-policy.mjs";
import { underPrefixes } from "./code-shunt.mjs";
import { removeFile, sessionStatePath, tmpStatePath } from "./tmp-state.mjs";

/** The source files whose calls the code index reads: a changed one may hold a call that
 *  a list of callers lacks. `tests/unit/test_plugin_source_extensions.py` holds each to
 *  the server's parsers. */
export const SOURCE_EXTENSIONS = new Set(
  (
    ".c .h .cc .cpp .cxx .hpp .hxx .py .js .jsx .mjs .cjs .ts .tsx .mts .cts .vue .svelte .go .rs " +
    ".java .kt .kts .cs .php .rb .swift .scala .sh .bash .proto"
  ).split(" "),
);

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
export function driftNote({ paths, changed, mine, isList, name, cut, compared = true, prefixes = [], state }) {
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
      (p) =>
        !answered.has(p) &&
        changed.has(p) &&
        changed.get(p) !== "deleted" &&
        SOURCE_EXTENSIONS.has(path.extname(p).toLowerCase()) &&
        underPrefixes(p, prefixes),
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
