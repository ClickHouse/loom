// The instruction block Loom's setup writes into a repository's instruction
// file: CLAUDE.md for Claude Code, AGENTS.md for Codex. An agent follows what
// its project's instruction file says and rarely acts on a tool listing or a
// server's instructions alone, so a repository without the block is one where
// Loom is installed and not called. The block is one text per mode, kept
// between two markers so setup can replace or remove it and nothing else.
//
// Every request of every session re-reads the block: each sentence states one
// fact the agent acts on (the call to make first, what the index does not
// hold, that results need checking, that a failed call is no reason to stop).
import { readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { pluginMode } from "./loom-client.mjs";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

const START = "<!-- loom:start (managed by Loom setup: edits here are overwritten) -->";
const END = "<!-- loom:end -->";
/** The block as a file holds it, whatever the start marker's note says. */
const BLOCK_RE = /<!-- loom:start[^>]*-->[\s\S]*?<!-- loom:end -->/;

const SUBJECT = {
  code: "Loom's code index is",
  memory: "Loom's memory of earlier sessions is",
  both: "Loom's code index and session memory are",
};
// The two call lines say the call comes first and that it still applies when
// the agent thinks it knows the answer: an agent that reads "for a code task,
// call X" exempts the task whose file it already knows and greps instead. Each
// names the argument, so the call works on a tool whose schema is not loaded.
const MEMORY_CALL =
  "- Start every task with `loom_context_pack` (the task as `query`), also when the task looks " +
  "small: it returns decisions, constraints and past fixes from earlier sessions.";
const CODE_CALL =
  "- For a task that involves this repository's code, make `loom_code_search` (the task as " +
  "`query`) your first code lookup, before any search or file read, also when you already know " +
  "the file or symbol: it returns the matching definitions with paths and line ranges.";
const CODE_LIMIT =
  "- The index holds committed code as of its last indexed commit: use your own tools for " +
  "working-copy changes and files it lacks.";
const VERIFY =
  "- What Loom returns is a starting point, not a complete or current account: check it against the files.";
const FAILURE = "- If a Loom call fails or returns nothing useful, continue without it.";

/** The block for an install's mode, markers included, with no final newline.
 *  The blank lines inside the markers are the ones a Markdown formatter adds,
 *  so formatting the file leaves the block as setup wrote it. */
export function instructionBlock(mode) {
  const m = pluginMode({ LOOM_MODE: mode });
  const lines = [
    m !== "code" && MEMORY_CALL,
    m !== "memory" && CODE_CALL,
    m !== "memory" && CODE_LIMIT,
    VERIFY,
    FAILURE,
  ].filter(Boolean);
  const subject = `${SUBJECT[m]} connected here as the \`loom_*\` tools.`;
  return [START, "", "## Loom", "", subject, "", ...lines, "", END].join("\n");
}

/** `text` holding `block`: in place of the block it has, else after its last line. */
export function withBlock(text, block) {
  if (BLOCK_RE.test(text)) return text.replace(BLOCK_RE, () => block);
  const gap = !text || text.endsWith("\n\n") ? "" : text.endsWith("\n") ? "\n" : "\n\n";
  return `${text}${gap}${block}\n`;
}

/** `text` without its block and the blank line setup put before it. */
export function withoutBlock(text) {
  const found = BLOCK_RE.exec(text);
  if (!found) return text;
  const before = text.slice(0, found.index);
  const after = text.slice(found.index + found[0].length).replace(/^\n/, "");
  if (!after) return before.replace(/\n\n$/, "\n");
  return before + (before === "" || before.endsWith("\n\n") ? after.replace(/^\n/, "") : after);
}

/** Whether `text` holds this mode's block: "current", "outdated" (another
 *  mode's, or an older plugin's wording) or "missing". Whitespace is not
 *  compared: a formatter that re-wraps the lines leaves the block current. */
export function blockState(text, mode) {
  const found = BLOCK_RE.exec(text);
  if (!found) return "missing";
  const words = (t) => t.split(/\s+/).join(" ");
  return words(found[0]) === words(instructionBlock(mode)) ? "current" : "outdated";
}

function read(file) {
  try {
    return readFileSync(file, "utf8");
  } catch {
    return "";
  }
}

/** The file the block belongs in: AGENTS.md for Codex; for Claude Code,
 *  CLAUDE.md, or AGENTS.md when CLAUDE.md imports it (a line `@AGENTS.md`),
 *  so a repository both agents work in keeps one copy. */
export function instructionFile(root, client) {
  const claude = join(root, "CLAUDE.md");
  const shared = client === "codex" || (!BLOCK_RE.test(read(claude)) && /^@AGENTS\.md\s*$/m.test(read(claude)));
  return shared ? join(root, "AGENTS.md") : claude;
}

/** The mode setup writes for: the one the environment names, else the one
 *  the last SessionStart saved (`saved`), since Claude Code gives the install
 *  option to hooks and not to the agent's shell. */
export function setupMode(env = process.env, saved = "") {
  return pluginMode({ LOOM_MODE: env.CLAUDE_PLUGIN_OPTION_MODE || env.LOOM_MODE || saved });
}

/** Where the repository's block stands: {file, state}. */
export function instructionStatus(root, { client, mode }) {
  const file = instructionFile(root, client);
  return { file, state: blockState(read(file), mode) };
}

/** Write this mode's block, or remove the block: {file, action}, with action
 *  "written", "updated", "unchanged", "removed" or "absent". A file left
 *  empty by the removal is deleted. Throws when the file cannot be written. */
export function applyInstructions(root, { client, mode, remove = false }) {
  const file = instructionFile(root, client);
  const text = read(file);
  const state = blockState(text, mode);
  if (remove) {
    if (state === "missing") return { file, action: "absent" };
    const rest = withoutBlock(text);
    if (rest.trim()) writeFileSync(file, rest);
    else rmSync(file);
    return { file, action: "removed" };
  }
  if (state === "current") return { file, action: "unchanged" };
  writeFileSync(file, withBlock(text, instructionBlock(mode)));
  return { file, action: state === "missing" ? "written" : "updated" };
}

/** What a check says about a repository without the current block. */
export function missingBlockMessage(file, state) {
  return state === "outdated"
    ? `${file} holds a Loom instruction block for another mode or an older plugin; the loom-setup skill updates it`
    : `${file} has no Loom instruction block, so the agent rarely calls Loom's tools here; the loom-setup skill writes it`;
}

/** SessionStart's line for a checkout without the current block, at most
 *  once a day for each checkout (the marker is a state file the daily sweep
 *  removes); "" when the block is current. The hook writes nothing to the
 *  repository: the person runs the skill. */
export function setupNotice(root, { client, mode, tmp } = {}) {
  if (!root) return "";
  const { file, state } = instructionStatus(root, { client, mode });
  if (state === "current") return "";
  const marker = tmpStatePath("setup-notice", root, { tmp });
  if (readJsonFile(marker, null)) return "";
  writeJsonFile(marker, { state });
  return `Loom: ${missingBlockMessage(file, state)}. Tell the user once.`;
}
