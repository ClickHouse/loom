// The instruction block Loom's setup writes into a repository's instruction
// file: CLAUDE.md for Claude Code, AGENTS.md for Codex. An agent follows what
// its project's instruction file says and rarely acts on a tool listing or a
// server's instructions alone, so a repository without the block is one where
// Loom's code index is connected and not called. The block is one text, kept
// between two markers so setup can replace or remove it and nothing else. It
// names a code tool only: the hooks already put Loom's memory in a session.
//
// Every request of every session re-reads the block: each sentence states one
// fact the agent acts on (the call to make first, what the index does not
// hold, that results need checking, that a failed call is no reason to stop).
import { existsSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { planeEnabled, pluginMode } from "./loom-client.mjs";
import { cachedUnindexed } from "./repo-scope.mjs";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

const START = "<!-- loom:start (managed by Loom setup: edits here are overwritten) -->";
const END = "<!-- loom:end -->";
/** The block as a file holds it, whatever the start marker's note says. The
 *  start marker is one line, and the match never runs past a second one: a
 *  start marker that lost its `-->` or its end is not paired with a later
 *  block's, which would take in the text between them. */
const BLOCK_RE = /<!-- loom:start[^>\n]*-->(?:(?!<!-- loom:start)[\s\S])*?<!-- loom:end -->/;
/** A marker's opening, whole or cut short: outside a block it is unpaired. */
const MARKER_RE = /<!-- loom:(?:start|end)/;

// The call line says the call comes first and that it still applies when the
// agent thinks it knows the answer: an agent that reads "for a code task,
// call X" exempts the task whose file it already knows and greps instead. It
// names the argument, so the call works on a tool whose schema is not loaded.
const LINES = [
  "- For a task that involves this repository's code, make `loom_code_search` (the task as " +
    "`query`) your first code lookup, before any search or file read, also when you already know " +
    "the file or symbol: it returns the matching definitions with paths and line ranges.",
  "- The index holds committed code as of its last indexed commit: use your own tools for " +
    "working-copy changes and files it lacks.",
  "- What Loom returns is a starting point, not a complete or current account: check it against the files.",
  "- If a Loom call fails or returns nothing useful, continue without it.",
];

/** The block, markers included, with no final newline. The blank lines
 *  inside the markers are the ones a Markdown formatter adds, so formatting
 *  the file leaves the block as setup wrote it. */
export function instructionBlock() {
  const subject = "Loom's code index is connected here as the `loom_*` tools.";
  return [START, "", "## Loom", "", subject, "", ...LINES, "", END].join("\n");
}

/** `text` holding `block`: in place of the block it has, else after its last
 *  line. The block takes the line ending the file uses. */
export function withBlock(text, block) {
  const eol = text.includes("\r\n") ? "\r\n" : "\n";
  const own = block.replaceAll("\n", eol);
  if (BLOCK_RE.test(text)) return text.replace(BLOCK_RE, () => own);
  const gap = !text || text.endsWith(eol + eol) ? "" : text.endsWith(eol) ? eol : eol + eol;
  return `${text}${gap}${own}${eol}`;
}

/** `text` without its block and the blank line setup put before it. A file
 *  that ended with no line ending, or with a blank line, before setup added
 *  the block ends with one line ending after it. */
export function withoutBlock(text) {
  const found = BLOCK_RE.exec(text);
  if (!found) return text;
  const before = text.slice(0, found.index);
  const after = text.slice(found.index + found[0].length).replace(/^\r?\n/, "");
  if (!after) return before.replace(/(\r?\n)\r?\n$/, "$1");
  return before + (before === "" || /\n\r?\n$/.test(before) ? after.replace(/^\r?\n/, "") : after);
}

/** Whether `text` holds the block: "current", "outdated" (an older plugin's
 *  wording, or an edited one) or "missing". Whitespace is not compared: a
 *  formatter that re-wraps the lines leaves the block current. */
export function blockState(text) {
  const found = BLOCK_RE.exec(text);
  if (!found) return "missing";
  const words = (t) => t.split(/\s+/).join(" ");
  return words(found[0]) === words(instructionBlock()) ? "current" : "outdated";
}

function read(file) {
  try {
    return readFileSync(file, "utf8");
  } catch {
    return "";
  }
}

/** The file's text for a write, "" where there is no file. Throws for a file
 *  that cannot be read and for bytes that are not UTF-8: a write from either
 *  would change what is outside the markers. A byte order mark stays. */
function readWhole(file) {
  let bytes;
  try {
    bytes = readFileSync(file);
  } catch (e) {
    if (e.code === "ENOENT") return "";
    throw e;
  }
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    throw new Error(`${file} is not UTF-8 text, so setup cannot change it and keep the rest as it is`);
  }
}

/** The file the block belongs in. Codex reads AGENTS.md. Claude Code reads
 *  CLAUDE.md at the root or under `.claude/`, and AGENTS.md where that file
 *  imports it (a line `@AGENTS.md`; `@../AGENTS.md` under `.claude/`), so a
 *  repository both agents work in keeps one copy. Of the files Claude Code
 *  reads, the one that already holds a block keeps it. */
export function instructionFile(root, client) {
  const agents = join(root, "AGENTS.md");
  if (client === "codex") return agents;
  const files = [join(root, "CLAUDE.md"), join(root, ".claude", "CLAUDE.md")];
  const own = files.find((f) => existsSync(f)) || files[0];
  const imports = own === files[0] ? /^@AGENTS\.md\s*$/m : /^@\.\.\/AGENTS\.md\s*$/m;
  const shared = imports.test(read(own));
  const holder = [...files, ...(shared ? [agents] : [])].find((f) => BLOCK_RE.test(read(f)));
  return holder || (shared ? agents : own);
}

/** The install's mode as a script in the agent's shell knows it. Claude Code
 *  gives the `mode` option to hooks and not to that shell, so the one the
 *  last SessionStart saved (`saved`) stands in for it, above `LOOM_MODE` as
 *  the option is for the hooks (`pluginMode`). */
export function setupMode(env = process.env, saved = "") {
  return pluginMode({ LOOM_MODE: env.CLAUDE_PLUGIN_OPTION_MODE || saved || env.LOOM_MODE });
}

/** Why a checkout gets no block, "" when it gets one. The block names a code
 *  tool: a `memory` install leaves the code plane out, and in a checkout a
 *  lookup found unindexed the search answers nothing. `dir` is any folder of
 *  the checkout. */
export function noBlockReason(dir, mode) {
  if (!planeEnabled("code", { LOOM_MODE: mode }))
    return "this install runs in memory mode, which leaves Loom's code index out";
  return cachedUnindexed(dir) ? "no Loom code index holds this checkout" : "";
}

/** Where the repository's block stands for `client`: {file, state, client}. */
export function instructionStatus(root, client) {
  const file = instructionFile(root, client);
  return { file, state: blockState(read(file)), client };
}

/** Write the block, or remove it: {file, action}, with action "written",
 *  "updated", "unchanged", "removed" or "absent". A file left empty by the
 *  removal is deleted. Throws, with the file untouched, when it holds a
 *  marker outside a whole block (a start marker whose end was lost, or the
 *  reverse) or more than one block: where the block ends, and which one
 *  stays, is the person's to say. Throws when the file cannot be read as
 *  UTF-8 text or cannot be written. */
export function applyInstructions(root, { client, remove = false }) {
  const file = instructionFile(root, client);
  const text = readWhole(file);
  const blocks = new RegExp(BLOCK_RE, "g");
  if (MARKER_RE.test(text.replace(blocks, ""))) {
    throw new Error(
      `${file} holds a Loom marker without its pair (a \`<!-- loom:start\` line with no ` +
        `\`${END}\` line after it, or the reverse); delete that line and run setup again`,
    );
  }
  const count = (text.match(blocks) || []).length;
  if (count > 1) throw new Error(`${file} holds ${count} Loom blocks; delete all but one and run setup again`);
  const state = blockState(text);
  if (remove) {
    if (state === "missing") return { file, action: "absent" };
    const rest = withoutBlock(text);
    if (rest.trim()) writeFileSync(file, rest);
    else rmSync(file);
    return { file, action: "removed" };
  }
  if (state === "current") return { file, action: "unchanged" };
  writeFileSync(file, withBlock(text, instructionBlock()));
  return { file, action: state === "missing" ? "written" : "updated" };
}

/** What a check says about a repository without the current block, with the
 *  command the person types: the skill runs only when invoked. */
export function missingBlockMessage(file, state, client) {
  const run = client === "codex" ? "$loom-setup" : "/loom:loom-setup";
  return state === "outdated"
    ? `${file} holds a Loom instruction block from an older plugin or with edits; \`${run}\` updates it`
    : `${file} has no Loom instruction block, so the agent rarely calls Loom's code tools here; \`${run}\` writes it`;
}

/** SessionStart's line for a checkout without the current block, at most
 *  once a day for each instruction file (the marker is a state file the
 *  daily sweep removes), so a client that reads another file of the checkout
 *  still hears about its own; "" when the block is current. The hook writes
 *  nothing to the repository: the person runs the skill. */
export function setupNotice(root, { client, tmp } = {}) {
  if (!root) return "";
  const { file, state } = instructionStatus(root, client);
  if (state === "current") return "";
  const marker = tmpStatePath("setup-notice", file, { tmp });
  if (readJsonFile(marker, null)) return "";
  writeJsonFile(marker, { state });
  return `Loom: ${missingBlockMessage(file, state, client)}. Tell the user once.`;
}
