// The plugin's three modes. Every hook script names the plane its work
// belongs to, and a session in one mode sends that plane's ops and the
// ledger's, nothing else.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  MODES,
  PLANES,
  planeEnabled,
  pluginMode,
  promptPointersAsked,
  promptPointersOn,
  promptRecallMode,
  unknownRecallValue,
} from "../lib/loom-client.mjs";
import { runSession } from "./mode-session.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const hookScripts = fs
  .readdirSync(path.join(root, "hooks"))
  .filter((f) => /^loom-[a-z-]+\.mjs$/.test(f))
  .map((f) => f.replace(/\.mjs$/, ""));

/** The planes a hook script names in its `planeEnabled("<plane>")` checks. */
function declared(script) {
  const src = fs.readFileSync(path.join(root, "hooks", `${script}.mjs`), "utf8");
  return [...new Set([...src.matchAll(/planeEnabled\("([a-z]+)"\)/g)].map((m) => m[1]))].sort();
}

test("the mode is the option, else LOOM_MODE, else both; a plane runs in its mode and in both", () => {
  assert.deepEqual(MODES, ["both", "memory", "code"]);
  assert.equal(pluginMode({}), "both");
  assert.equal(pluginMode({ CLAUDE_PLUGIN_OPTION_MODE: " Code " }), "code");
  assert.equal(pluginMode({ LOOM_MODE: "memory" }), "memory");
  // The option also picked the MCP listing, so it outranks the variable.
  assert.equal(pluginMode({ CLAUDE_PLUGIN_OPTION_MODE: "memory", LOOM_MODE: "code" }), "memory");
  // A value that is no mode is the default, as the server reads an unknown `?mode=`.
  for (const v of ["", "all", "index", "${user_config.mode}"]) assert.equal(pluginMode({ LOOM_MODE: v }), "both", v);
  const runs = (mode) => PLANES.filter((plane) => planeEnabled(plane, { LOOM_MODE: mode }));
  assert.deepEqual(runs("both"), ["memory", "code", "ledger"]);
  assert.deepEqual(runs("memory"), ["memory", "ledger"]);
  assert.deepEqual(runs("code"), ["code", "ledger"]);
  assert.throws(() => planeEnabled("tracker", {}), /unknown plane/);
});

test("every hook script names its plane, and HOOKS.md lists the same planes for it", () => {
  assert.ok(hookScripts.length >= 19, `found only ${hookScripts.length} hook scripts; the scan is broken`);
  // A Windows checkout has CRLF.
  const doc = fs.readFileSync(path.join(root, "hooks", "HOOKS.md"), "utf8").replace(/\r\n/g, "\n");
  const section = doc.slice(doc.indexOf("\n## Modes\n")).split(/\n## /)[1] || "";
  const listed = {};
  for (const row of section.matchAll(/^\| (loom-[a-z-]+) +\| ([^|]+)\|/gm)) {
    listed[row[1]] = [...new Set(row[2].match(/\b(?:memory|code|ledger)\b/g) || [])].sort();
  }
  for (const script of hookScripts) {
    const planes = declared(script);
    assert.ok(planes.length, `${script} names no plane: gate it with planeEnabled("memory" | "code" | "ledger")`);
    for (const plane of planes) assert.ok(PLANES.includes(plane), `${script}: ${plane} is no plane`);
    assert.deepEqual(listed[script], planes, `${script}: the Modes table in HOOKS.md and the script disagree`);
  }
  assert.deepEqual(Object.keys(listed).sort(), [...hookScripts].sort(), "the Modes table lists a script that is gone");
});

// What the scripted session sends, by plane. The prompt's search is the code
// pointers', which an install turns on (`prompt_pack`).
const CODE = ["code.impact", "code.index_status", "code.outline", "code.repos", "code.test_gate"];
const POINTERS = ["code.search"];
const LEDGER = ["cost.record_turns", "run.begin", "run.complete"];
const MEMORY = [
  "collection.list",
  "context.pack",
  "conversation.append",
  "memory.for_file",
  "memory.set_from_messages",
  "namespace.audit",
  "observe.crystallize",
  "observe.record",
  "session.brief_save",
  "task.counts",
  "working_memory.set",
];

test("a session sends its mode's ops and no other: prompt, read, grep, edit, test run, stop, session end", async () => {
  const [both, unset, memory, code] = await Promise.all(
    ["both", undefined, "memory", "code"].map((mode) => runSession({ mode })),
  );
  assert.deepEqual(both.ops, [...CODE, ...LEDGER, ...MEMORY].sort());
  assert.deepEqual(unset.ops, both.ops, "the default is both");
  // Index only: nothing of the session is captured, and nothing is handed to the server to extract.
  assert.deepEqual(code.ops, [...CODE, ...LEDGER].sort());
  // Memory only: no code request.
  assert.deepEqual(memory.ops, [...LEDGER, ...MEMORY].sort());
  // What the hooks add to the first request of a session with nothing to recall.
  // Where the session lists code tools, its MCP connection carries the indexed
  // checkout: the server names the namespace on a code call and tags a save, so
  // the session is told neither. A memory-only connection carries no checkout,
  // and its session is told the tag.
  for (const s of [both, unset, code]) assert.equal(s.startText + s.promptContext, "");
  assert.match(memory.startText, /^# Loom memory primer: Save memory about this repository[^\n]*\n$/);
  assert.equal(memory.promptContext, "");
});

test("the pointers switch is prompt_pack; prompt_context stops the lookup and leaves the switch as it is", () => {
  const PACK = { CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "true" };
  for (const env of [{}, { LOOM_PROMPT_CONTEXT: "off" }, { ...PACK, LOOM_PROMPT_PACK: "off" }]) {
    assert.equal(promptPointersAsked(env), false, JSON.stringify(env));
    assert.equal(promptPointersOn(env), false, JSON.stringify(env));
  }
  for (const env of [PACK, { LOOM_PROMPT_PACK: "on" }, { ...PACK, LOOM_PROMPT_CONTEXT: "on" }]) {
    assert.equal(promptPointersAsked(env), true, JSON.stringify(env));
    assert.equal(promptPointersOn(env), true, JSON.stringify(env));
  }
  // Asked for and silenced: no lookup runs, and what the instruction block follows is unchanged.
  for (const silenced of [{ LOOM_PROMPT_CONTEXT: "off" }, { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }]) {
    assert.equal(promptPointersAsked({ ...PACK, ...silenced }), true);
    assert.equal(promptPointersOn({ ...PACK, ...silenced }), false);
  }
});

test("the recall's mode: first unless set, on for every on-word, off for the rest, which the status check names", () => {
  const option = (v) => ({ CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: v });
  assert.equal(promptRecallMode({}), "first");
  assert.equal(promptRecallMode(option(" First ")), "first");
  // `prompt_recall` is free text at install: the words every other switch reads as on.
  for (const v of ["on", "ON", "true", "True", "1", "yes", " yes "]) {
    assert.equal(promptRecallMode(option(v)), "on", v);
    assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: v }), "on", v);
    assert.equal(unknownRecallValue(option(v)), "", v);
  }
  for (const v of ["off", "false", "0", "no", "No"]) {
    assert.equal(promptRecallMode(option(v)), "off", v);
    assert.equal(unknownRecallValue(option(v)), "", v);
  }
  // A value that names no mode sends nothing, and is named.
  for (const v of ["always", "fisrt", "every"]) {
    assert.equal(promptRecallMode(option(v)), "off", v);
    assert.equal(unknownRecallValue(option(v)), v, v);
    assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: v }), v, v);
  }
  assert.equal(unknownRecallValue({}), "");
  assert.equal(unknownRecallValue(option("first")), "");
  // The variable outranks the option, as for the mode itself.
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "on", ...option("always") }), "");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "on", ...option("always") }), "on");
  // A blank variable is unset: the option stands, else the default.
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  " }), "first");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  ", ...option("on") }), "on");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  ", ...option("always") }), "off");
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "  ", ...option("always") }), "always");
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "  " }), "");
  // Only the first characters of the value are printed.
  assert.equal(unknownRecallValue(option("x".repeat(200))), "x".repeat(24));
  // The prompt's context off rules every mode out.
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "yes", LOOM_PROMPT_CONTEXT: "off" }), "off");
});

test("the prompt's text goes to the code index only where the install turns the pointers on", async () => {
  const [both, code, memory, silenced] = await Promise.all([
    runSession({ pointers: true }),
    runSession({ mode: "code", pointers: true }),
    runSession({ mode: "memory", pointers: true }),
    runSession({ pointers: true, env: { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" } }),
  ]);
  assert.deepEqual(both.ops, [...CODE, ...POINTERS, ...LEDGER, ...MEMORY].sort());
  assert.deepEqual(code.ops, [...CODE, ...POINTERS, ...LEDGER].sort());
  // Memory mode sends no code request, whatever the option says.
  assert.deepEqual(memory.ops, [...LEDGER, ...MEMORY].sort());
  // The option that turns off everything a prompt gets outranks it.
  assert.deepEqual(silenced.ops, [...CODE, ...LEDGER, ...MEMORY].sort());
});

test("the other wirings name their mode in LOOM_MODE", async () => {
  const code = await runSession({ env: { LOOM_MODE: "code" } });
  assert.deepEqual(code.ops, [...CODE, ...LEDGER].sort());
});
