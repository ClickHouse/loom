// The memories a session likely used. What Loom put in the agent's context is compared, on
// this machine, with the calls the agent makes after it: a memory is likely used when a
// call holds a command, flag, variable or path of it that nobody in the session had
// mentioned before. So what the person typed, what a subagent's task names and what the
// agent had already used say nothing, and nor does the call that brings a memory: the note
// about a file comes because the agent opens that file.
//
// The run's close sends the keys (hooks/loom-run.mjs). The log (lib/session-log.mjs) holds
// keys and hashes, never text. A line is one of:
//   {t, e: "served", a, k: [key], h: [hash]}  a memory put in the context of the agent `a`,
//                                             "" for the main thread
//   {t, e: "call", a, h}                      a tool call of the agent `a`, at its start
//   {t, e: "said", h}                         a prompt, or the task a subagent was given
//
// Loaded by likelyUsedLib (lib/recall-gate.mjs), which reads the switch.

import { MEMORY_SERVED_TOOL_RE } from "./after-tool.mjs";
import { ownWords } from "./error-recall.mjs";
import { commandsNamed, commandsRun } from "./error-signature.mjs";
import { resolveScope } from "./loom-client.mjs";
import { PRIVATE_SECTION, rowKeys } from "./prompt-recall.mjs";
import { runMayName, servedMemoryRows } from "./run-hook.mjs";
import { appendLog, readLog } from "./session-log.mjs";
import { callFiles } from "./session-paths.mjs";
import { commandText, normalizeToolName } from "./shell-command.mjs";
import { hash8, pathKeys } from "./topic-shift.mjs";

const LOG = "likely-used";
const LOG_MAX = 1024 * 1024;
/** The keys a run's close takes (`memories_likely_used`, server/tasks/api/models_run.py). */
export const LIKELY_KEYS_MAX = 100;
/** The pieces kept of one memory, and of one call, prompt or task. */
const SERVED_PIECES = 8;
const CALL_PIECES = 40;
/** The characters read of a prompt or a command: either can hold a pasted file. */
const TEXT_MAX = 64 * 1024;

const FLAG = /(?<![\w-])--[a-z][\w-]{3,}/g;
const VARIABLE = /\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/g;
// What no path holds, and the dot that ends a sentence.
const PATH_BREAK = /[^\p{L}\p{N}_.@~+/\\-]+|\.(?![\p{L}\p{N}_])/u;
// Every session has these, whatever it was served.
const COMMON = new Set([
  ..."--help --version --verbose --force --quiet".split(" "),
  ...["git status", "git diff", "git add", "git commit", "git log", "git push", "npm install"],
]);

/** The specific pieces of `text`, hashed, each once and at most `max`: those of `commands`
 *  (`{ program, sub }`, error-signature.mjs's) that have a subcommand, its flags, its
 *  variables and the last two parts of each path with an extension. */
function piecesOf(text, commands, max) {
  const words = [
    ...commands.filter(({ sub }) => sub).map(({ program, sub }) => `${program} ${sub}`),
    ...(text.match(FLAG) ?? []),
    ...(text.match(VARIABLE) ?? []),
  ];
  const paths = text.split(PATH_BREAK).filter((word) => /[/\\]/.test(word) && /\.[a-z]\w{0,7}$/i.test(word));
  const hashes = [
    ...[...new Set(words)].filter((word) => !COMMON.has(word)).map(hash8),
    ...[...new Set(paths)].map((file) => pathKeys(file)[1]),
  ];
  return [...new Set(hashes.filter(Boolean))].slice(0, max);
}

/** The pieces of a memory's text as printed: its commands are those in its code, since
 *  prose ("make sure") reads as one too. */
function servedPieces(printed) {
  const text = ownWords(printed);
  const code = text.split(/`+/).filter((_, i, parts) => i % 2 === 1 && i < parts.length - 1);
  return piecesOf(text, commandsNamed(code.join("\n")), SERVED_PIECES);
}

/** The pieces of a tool call: the files it reads or edits and its shell command. */
function callPieces(payload) {
  const shell = ["Bash", "PowerShell"].includes(normalizeToolName(payload.tool_name));
  const command = shell ? commandText(payload.tool_input).slice(0, TEXT_MAX) : "";
  const files = callFiles(payload).map((file) => pathKeys(file)[1]);
  const pieces = [...files.filter(Boolean), ...piecesOf(command, commandsRun(command), CALL_PIECES)];
  return [...new Set(pieces)].slice(0, CALL_PIECES);
}

const note = (sessionId, line) => appendLog(LOG, sessionId, line, { max: LOG_MAX });

/** The keys that the memory a pack cites as `cite` can have (rowKeys): the server drops one
 *  that names no memory. None for another plane's record, nor for a namespace other than
 *  `home`, whose keys are never sent, unless the memory is the person's own private note. */
export function memoryKeys(cite, home, { isPrivate = false } = {}) {
  const [, namespace, row] = /^memory:([^/]*)\/(.+)$/s.exec(cite) ?? [];
  return row && (isPrivate || namespace === home) ? rowKeys(row) : [];
}

/** The records of a pack that a hook printed, `{ cite, text, section }` each, as noteServed
 *  takes them. */
export const packRecords = (printed, home) =>
  printed.map(({ cite, text, section }) => ({
    keys: memoryKeys(cite, home, { isPrivate: section === PRIVATE_SECTION }),
    text,
  }));

/** The rows of a file's block (lookupFileContext's), as noteServed takes them: a row's `id`
 *  is its namespace and key. */
export const fileRecords = (rows, home) =>
  rows
    .filter((row) => row.private || row.id.startsWith(`${home}/`))
    .map(({ id, line }) => ({ keys: [id.slice(id.indexOf("/") + 1)], text: line }));

/** Note what the tool call of `payload` uses, at its start: a memory that came while it
 *  ran did not lead to it. */
function noteToolCall(payload) {
  const h = callPieces(payload);
  if (!h.length) return;
  const t = Date.now() - (Number(payload.duration_ms) || 0);
  note(payload.session_id, { t, e: "call", a: payload.agent_id || "", h });
}

/** Note the memories put in the context of `agentId`: `records` are `{ keys, text }` each,
 *  `text` as printed. `call` is the payload of the tool call that brought them, noted before
 *  them: it uses what the agent was served earlier, and not these. */
export function noteServed(sessionId, agentId, records, { call } = {}) {
  const lines = records
    .filter(({ keys }) => keys.length)
    .map(({ keys, text }) => ({ k: keys, h: servedPieces(text) }))
    .filter(({ h }) => h.length);
  if (!lines.length) return;
  if (call) noteToolCall(call);
  const t = Date.now();
  for (const line of lines) note(sessionId, { t, e: "served", a: agentId || "", ...line });
}

/** Note what a prompt, or the task a subagent was given, mentions. */
export function noteSpoken(sessionId, prompt) {
  const text = String(prompt || "").slice(0, TEXT_MAX);
  const h = piecesOf(text, commandsNamed(text), CALL_PIECES);
  if (h.length) note(sessionId, { t: Date.now(), e: "said", h });
}

/** The memories a Loom tool's result served that a run may name (runMayName), as noteServed
 *  takes them. A row that names no namespace is of the one the call named, else of the
 *  person's home. */
function toolRecords({ tool_input: input, tool_response: result, cwd }) {
  let home;
  const atHome = (namespace) => !namespace || namespace === (home ??= resolveScope(cwd || process.cwd()).namespace);
  return servedMemoryRows(result)
    .filter((row) => runMayName(row) && (row.private || atHome(row.namespace || input?.namespace)))
    .map((row) => {
      const text = row.content_excerpt ?? row.value ?? "";
      return { keys: [row.memory_key], text: typeof text === "string" ? text : JSON.stringify(text) };
    });
}

/** Note a finished tool call, failed or not, and the memories it served. */
export function noteAgentCall(payload) {
  noteToolCall(payload);
  if (MEMORY_SERVED_TOOL_RE.test(payload.tool_name)) {
    noteServed(payload.session_id, payload.agent_id, toolRecords(payload));
  }
}

// Lines of one moment: a call that began as a memory came did not use it.
const ORDER = { said: 0, call: 1, served: 2 };

/** The keys of the memories the session likely used, LIKELY_KEYS_MAX at most. An agent uses
 *  only what it was served itself. Read by time: hooks that run side by side append in no
 *  order. */
export function likelyUsed(sessionId) {
  const said = new Set();
  const offered = new Map(); // `<hash> <agent>` -> the keys of the memories that hold it
  const used = new Set();
  const lines = readLog(LOG, sessionId).filter(({ h }) => Array.isArray(h));
  for (const { e, a, k, h } of lines.sort((x, y) => x.t - y.t || ORDER[x.e] - ORDER[y.e])) {
    for (const hash of h) {
      if (said.has(hash)) continue;
      const at = `${hash} ${a}`;
      if (e === "served") offered.set(at, [...(offered.get(at) ?? []), ...k]);
      else if (e === "call") for (const key of offered.get(at) ?? []) used.add(key);
    }
    if (e !== "served") for (const hash of h) said.add(hash);
  }
  return [...used].slice(0, LIKELY_KEYS_MAX);
}
