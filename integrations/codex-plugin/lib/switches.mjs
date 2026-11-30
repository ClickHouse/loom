// What the environment and the install's options turn on: the switches and
// numbers every script reads, the mode and its planes, a prompt's lookups and
// the test gate. Pure readers of `env`, with no import: the launcher
// (hooks/loom-record.mjs) reads them to tell whether a tool call leaves it
// anything to do before it loads the client, and lib/loom-client.mjs exports
// them to every other script.

// --- switches and numbers from the environment ------------------------------
const ON_WORDS = new Set(["on", "true", "1", "yes"]);
const OFF_WORDS = new Set(["off", "false", "0", "no"]);

/** A boolean setting: on/true/1/yes or off/false/0/no, any case; unset or
 *  anything else is `fallback`. */
export function envSwitch(name, fallback, env = process.env) {
  const v = String(env[name] ?? "")
    .trim()
    .toLowerCase();
  if (ON_WORDS.has(v)) return true;
  if (OFF_WORDS.has(v)) return false;
  return fallback;
}

/** A numeric setting clamped to [min, max]; unset, empty or not a number
 *  is `fallback`. */
export function envNumber(name, fallback, { min = -Infinity, max = Infinity, env = process.env } = {}) {
  const raw = String(env[name] ?? "").trim();
  const n = raw === "" ? Number.NaN : Number(raw);
  return Number.isFinite(n) ? Math.min(max, Math.max(min, n)) : fallback;
}

// --- mode and planes ----------------------------------------------------------
// What a hook sends belongs to one of three planes. `memory` is everything the
// session's memory is made of or read from: tool observations, the
// conversation, briefs, the working-memory note, the session hand-off the
// server extracts facts from, recall and a file's memories. `code` is the
// code index: the shunt, prompt pointers, the blast radius, the test gate and
// their outcome reports. `ledger` is the session's own record, the run and
// its usage counters. The install's mode picks the planes: `both` runs all
// three, `memory` and `code` run that plane and the ledger.
export const MODES = ["both", "memory", "code"];
export const PLANES = ["memory", "code", "ledger"];

/** The install's mode: the `mode` option, which also picks the listing of
 *  Claude Code's MCP entry, else LOOM_MODE (the wirings with no install
 *  option: Codex, a hand-wired client). Anything else is `both`. */
export function pluginMode(env = process.env) {
  const v = String(env.CLAUDE_PLUGIN_OPTION_MODE || env.LOOM_MODE || "")
    .trim()
    .toLowerCase();
  return MODES.includes(v) ? v : "both";
}

/** Whether the install's mode runs `plane`. Every hook script names its
 *  plane in a call to this (tests/plugin-modes.test.mjs holds each to it). */
export function planeEnabled(plane, env = process.env) {
  if (!PLANES.includes(plane)) throw new Error(`unknown plane ${plane}`);
  const mode = pluginMode(env);
  return plane === "ledger" || mode === "both" || mode === plane;
}

// --- what a prompt gets -------------------------------------------------------
// Two lookups can answer a prompt before the model reads it: the code index's
// pointers (hooks/loom-prompt-pack.mjs) and the memory recall
// (hooks/loom-prompt-recall.mjs). Each reads its switch here, the environment
// above the install option, and `prompt_context` rules both out.

/** Whether the plugin may add anything to a prompt: on unless
 *  LOOM_PROMPT_CONTEXT, else the `prompt_context` option, turns it off, for a
 *  session whose prompt already carries Loom's answer. */
export function promptContextOn(env = process.env) {
  return envSwitch("LOOM_PROMPT_CONTEXT", envSwitch("CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT", true, env), env);
}

/** Whether the install asks for the code index's pointers: off unless
 *  LOOM_PROMPT_PACK, else the `prompt_pack` option, turns it on. The
 *  repository's instruction block follows this answer alone
 *  (lib/agent-instructions.mjs): the block is a committed file, and
 *  `prompt_context` off is one session's or one pipeline's choice. */
export function promptPointersAsked(env = process.env) {
  return envSwitch("LOOM_PROMPT_PACK", envSwitch("CLAUDE_PLUGIN_OPTION_PROMPT_PACK", false, env), env);
}

/** Whether a prompt is searched in the code index for pointers: asked for
 *  (`promptPointersAsked`), with the prompt's context on. */
export function promptPointersOn(env = process.env) {
  return promptPointersAsked(env) && promptContextOn(env);
}

/** The recall's setting as written: LOOM_PROMPT_RECALL, else the
 *  `prompt_recall` option, trimmed and in lower case; "" when neither is set.
 *  A blank variable is unset, as for `envSwitch`, and leaves the option in force. */
function promptRecallValue(env) {
  const word = (v) =>
    String(v ?? "")
      .trim()
      .toLowerCase();
  return word(env.LOOM_PROMPT_RECALL) || word(env.CLAUDE_PLUGIN_OPTION_PROMPT_RECALL);
}

/** The prompt recall's mode, `first`, `on` or `off`: `first` when nothing is
 *  set, `on` for any word `envSwitch` reads as on, and `off` for every other
 *  value (`unknownRecallValue` names one that is no word of either kind). */
export function promptRecallMode(env = process.env) {
  const v = promptRecallValue(env) || "first";
  if (!promptContextOn(env)) return "off";
  if (v === "first") return v;
  return ON_WORDS.has(v) ? "on" : "off";
}

/** A recall setting that names no mode, "" when it names one or nothing is
 *  set. `prompt_recall` is free text at install: such a value turns the recall
 *  off, and the status check prints it, so only its first characters: text
 *  pasted into the wrong option is not shown whole. */
export function unknownRecallValue(env = process.env) {
  const v = promptRecallValue(env);
  return !v || v === "first" || ON_WORDS.has(v) || OFF_WORDS.has(v) ? "" : v.slice(0, 24);
}

// --- the test gate -------------------------------------------------------------
// Read here and not in lib/test-gate.mjs: the launcher asks whether the gate
// holds stops to leave its script unloaded at a Stop.

/** What the test gate does (hooks/loom-test-gate.mjs), from LOOM_TEST_GATE,
 *  else the `stop_test_gate` option. `advise`, when nothing is set: an edited
 *  file's own test is named on the tool call that edited it, and no stop is
 *  held. `stop` (the option on): it is named, and the stop of a session
 *  that ran no test since its last code change is held once. `block`: nothing
 *  is named at edit time, and a stop is held until the named tests ran.
 *  `off`: neither. An on-word, or any other word, reads as nothing set. */
export function gateMode(env = process.env) {
  const v = String(env.LOOM_TEST_GATE ?? "")
    .trim()
    .toLowerCase();
  if (["advise", "stop", "block"].includes(v)) return v;
  if (OFF_WORDS.has(v)) return "off";
  return envSwitch("CLAUDE_PLUGIN_OPTION_STOP_TEST_GATE", false, env) ? "stop" : "advise";
}

/** Whether the gate names a file's own test, at edit time and with a prompt. */
export function gateAdvises(env = process.env) {
  return ["advise", "stop"].includes(gateMode(env));
}

/** Whether the gate may hold a stop: it asks nothing at Stop otherwise. */
export function gateHoldsStop(env = process.env) {
  return ["stop", "block"].includes(gateMode(env));
}
