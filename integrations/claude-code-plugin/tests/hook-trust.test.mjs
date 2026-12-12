import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath } from "../lib/durable-state.mjs";
import { noteHookRan, noteToolRan, untrustedHooks } from "../lib/hook-trust.mjs";

const CODEX_HOOKS = JSON.parse(
  fs.readFileSync(fileURLToPath(new URL("../../codex-plugin/hooks/hooks.json", import.meta.url)), "utf8"),
);
const PROMPT_SCRIPTS = ["loom-session-switch.mjs", "loom-run.mjs", "loom-prompt-recall.mjs", "loom-prompt-pack.mjs"];
const HOUR = 3600 * 1000;

function home(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-trust-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return { HOME: dir };
}

const marker = (env, script, event = "UserPromptSubmit") => durablePath("hooks", `codex-${script}-${event}`, { env });
const ranAt = (env, script, ms, event = "UserPromptSubmit") => {
  noteHookRan(script, event, "codex", { env, now: ms });
  fs.utimesSync(marker(env, script, event), new Date(ms), new Date(ms));
};

test("only a Codex hook leaves a marker, touched at most every ten minutes", (t) => {
  const env = home(t);
  noteHookRan("loom-run.mjs", "SessionEnd", "claude-code", { env });
  assert.equal(fs.existsSync(marker(env, "loom-run.mjs", "SessionEnd")), false);
  const now = Date.now();
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now });
  const file = marker(env, "loom-run.mjs", "SessionEnd");
  assert.equal(fs.readFileSync(file, "utf8"), "");
  assert.equal(fs.existsSync(marker(env, "loom-run.mjs")), false, "one marker per event");
  const old = new Date(now - 5 * 60 * 1000);
  fs.utimesSync(file, old, old);
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now });
  assert.ok(Math.abs(fs.statSync(file).mtimeMs - old.getTime()) < 2, "touched five minutes ago: left alone");
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now: now + 20 * 60 * 1000 });
  assert.ok(fs.statSync(file).mtimeMs > old.getTime() + 1000);
});

test("a prompt hook that has not run since its neighbours is named", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS.slice(1)) ranAt(env, script, now - HOUR / 2);
  ranAt(env, "loom-session-switch.mjs", now - 30 * HOUR);
  const row = untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now, codexRoot: true });
  assert.equal(row.grade, "WARN");
  assert.equal(
    row.detail,
    "Codex has not run 1 Loom hook(s) here: loom-session-switch. Trust them in /hooks; until then a loom: switch may not take effect.",
  );
});

test("every wired hook run recently passes; old markers or another client say nothing", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS) ranAt(env, script, now - HOUR / 2);
  assert.deepEqual(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now }), {
    grade: "PASS",
    detail: "every wired Loom hook has run recently",
  });
  assert.equal(untrustedHooks({ client: "claude-code", wiring: CODEX_HOOKS, env, now }), null);
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now: now + 30 * 24 * HOUR }), null);
});

test("no marker at all warns only from the Codex plugin", (t) => {
  const env = home(t);
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, codexRoot: true }).grade, "WARN");
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, codexRoot: false }), null);
});

test("a Loom tool call the tool hold did not run before names the hold", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS) ranAt(env, script, now - HOUR / 2);
  const call = marker(env, "loom-tool-call", "PostToolUse");
  // Only a PostToolUse of a Loom tool under Codex marks a call.
  noteToolRan("PostToolUse", "mcp__loom__memory_set", "claude-code", { env, now });
  noteToolRan("PreToolUse", "mcp__loom__memory_set", "codex", { env, now });
  noteToolRan("PostToolUse", "Bash", "codex", { env, now });
  assert.equal(fs.existsSync(call), false);
  noteToolRan("PostToolUse", "mcp__loom__memory_set", "codex", { env, now });
  assert.equal(fs.existsSync(call), true);
  fs.utimesSync(call, new Date(now - HOUR / 2), new Date(now - HOUR / 2));
  const row = untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now });
  assert.equal(row.grade, "WARN");
  assert.match(row.detail, /Codex has not run 1 Loom hook\(s\) here: loom-tool-hold\./);
  // The hold ran with the call: nothing is wrong.
  ranAt(env, "loom-tool-hold.mjs", now - HOUR / 2, "PreToolUse");
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now }).grade, "PASS");
});
