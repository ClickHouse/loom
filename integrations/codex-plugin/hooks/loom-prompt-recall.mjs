#!/usr/bin/env node
// loom-prompt-recall — UserPromptSubmit.
//
// One bounded context.pack(mode=task) restricted to the planes a prompt can
// use mid-session — memories, decisions, procedures — with the prompt as the
// query. Injects the plane-tagged blocks the session has not seen, only when
// memory is not abstaining and its retrieval_confidence clears the bar. Whole
// records (one is cut, at a sentence and with its key, only when it is the one
// record there is to give), and none that states code as it was before a
// change the checkout's HEAD already holds, and none that is linked to a file
// of the checkout the prompt does not name: loom-file-context adds that one
// when the session reads the file (lib/prompt-recall.mjs).
//
//   LOOM_PROMPT_RECALL=first           (default) one attempt, on the first qualifying prompt
//   LOOM_PROMPT_RECALL=on|off          every qualifying prompt | never
//                                      (the install option `prompt_recall` does the same;
//                                      true, yes and 1 read as on, any other value as off)
//   LOOM_PROMPT_CONTEXT=off            never, whatever the mode above (the install
//                                      option `prompt_context`)
//   LOOM_PROMPT_RECALL_MIN_CONF=0.5    skip below this retrieval_confidence
//   LOOM_PROMPT_RECALL_TOP_K=3         hits per plane
//   LOOM_PROMPT_RECALL_BUDGET=600      context.pack token_budget
//   LOOM_PROMPT_RECALL_MAX_CHARS=1600  injected text cap; a record that does not fit is left
//                                      out, and the first is cut to the cap, at a sentence,
//                                      when none fits

import fs from "node:fs";
import path from "node:path";
import {
  envNumber,
  envSwitch,
  gitToplevel,
  pathUnder,
  planeEnabled,
  postBounded,
  promptRecallMode,
  readStdinJson,
  requestTimeoutMs,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { codeLookup, memoryRequested, searchQuery, shouldRecall } from "../lib/prompt-pack.mjs";
import {
  acceptPack,
  DEFAULT_MAX_CHARS,
  heldCommits,
  leftToFileHook,
  recallBody,
  recallPayload,
  renderRecall,
} from "../lib/prompt-recall.mjs";
import { readJsonFile, sessionStatePath, writeCursor, writeJsonFile } from "../lib/tmp-state.mjs";

// "first" recalls once, when the task is stated, and leaves later lookups to
// the model: one bounded call per session.
const MODE = promptRecallMode();
const ENABLED = planeEnabled("memory") && MODE !== "off";
// loom-file-context's own switch: off, no read of a file adds a record.
const FILE_HOOK = envSwitch("LOOM_FILE_CONTEXT", true);
const MIN_CONF = envNumber("LOOM_PROMPT_RECALL_MIN_CONF", 0.5, { min: 0, max: 1 });
const TOP_K = Math.round(envNumber("LOOM_PROMPT_RECALL_TOP_K", 3, { min: 1, max: 5 }));
const BUDGET = Math.round(envNumber("LOOM_PROMPT_RECALL_BUDGET", 600, { min: 200, max: 2000 }));
const MAX_CHARS = Math.round(envNumber("LOOM_PROMPT_RECALL_MAX_CHARS", DEFAULT_MAX_CHARS, { min: 200 }));

// context.pack's `deadline_ms` takes no more than a minute.
const MAX_DEADLINE_MS = 60000;

const firstMarkerPath = (sessionId) => sessionStatePath("prompt-recall-first", sessionId, { ext: "" });

/** Whether `rel` is a file of the checkout at `root`, as the file hook reads one. */
function checkoutFile(root, rel) {
  const abs = path.resolve(root, rel);
  try {
    return fs.statSync(abs).isFile() && pathUnder(root, abs) !== null;
  } catch {
    return false;
  }
}

/** `defer` for renderRecall: the records of the pack that the file hook adds
 *  when the session reads their file, so the prompt does not get them on
 *  likeness alone (leftToFileHook). None where no file hook follows, for a
 *  prompt that asks memory, and outside a checkout whose repository the
 *  scope names (`scope.repo`: memory.for_file follows a record's links only
 *  into the repository its request names); git is asked for the checkout only
 *  when the pack lists a place in code. */
function fileHookDefers(res, prompt, cwd, scope, asksMemory) {
  const places = res.section_meta?.memories?.code_places;
  if (!FILE_HOOK || asksMemory || !scope.repo || !places || !Object.keys(places).length) return undefined;
  const root = gitToplevel(cwd);
  if (!root) return undefined;
  return (cite) => leftToFileHook(places[cite], prompt, (rel) => checkoutFile(root, rel));
}

export function firstPromptDone(sessionId) {
  return fs.existsSync(firstMarkerPath(sessionId));
}

export function markFirstPromptDone(sessionId) {
  writeCursor(firstMarkerPath(sessionId), Date.now());
}

async function main() {
  if (!ENABLED) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const payload = await readStdinJson();
  const prompt = String(payload.prompt || "");
  // A prompt that names a definition is the code index's to answer, where the code
  // plane runs: by the pointers when they are on, else by the agent's own lookup.
  const lookup = MODE === "first" && planeEnabled("code") ? codeLookup(prompt, token) : null;
  const asksMemory =
    memoryRequested(prompt) ||
    /\b(?:remember|recall|memory|memories|decisions?|conventions?|lessons?|preferences?|constraints?)\b/i.test(
      searchQuery(prompt),
    );
  const namedCodeOnly = lookup?.name && !asksMemory;
  if (!shouldRecall(prompt, asksMemory) || namedCodeOnly) {
    scheduleExit(0);
    return;
  }
  if (MODE === "first" && firstPromptDone(payload.session_id)) {
    scheduleExit(0);
    return;
  }
  if (MODE === "first") markFirstPromptDone(payload.session_id);

  const cwd = payload.cwd || process.cwd();
  const scope = resolveScope(cwd);
  // One number for both ends: the hook stops waiting at `bound`, and the server
  // answers with the sections that finished by three quarters of it (`deadline_ms`).
  const bound = Math.min(MAX_DEADLINE_MS, Math.max(1, Math.round(requestTimeoutMs())));
  const res = await postBounded(
    "context.pack",
    recallBody(scope, payload, prompt, { budget: BUDGET, topK: TOP_K, deadlineMs: bound }),
    { token, serverUrl: resolveServerUrl(), timeoutMs: bound },
  );
  if (!acceptPack(res, MIN_CONF)) {
    scheduleExit(0);
    return;
  }

  const sp = sessionStatePath("prompt-recall", payload.session_id);
  // The commits the pack lists that HEAD has, asked of git together and beside
  // the event's other scripts: the prompt waits a second for them at most.
  const held = await heldCommits(res, cwd);
  const holds = (commit) => held.has(commit);
  const defer = fileHookDefers(res, prompt, cwd, scope, asksMemory);
  const { text, seen: nextSeen } = renderRecall(res, readJsonFile(sp, []), {
    cap: 3,
    maxChars: MAX_CHARS,
    holds,
    defer,
  });
  writeJsonFile(sp, nextSeen);
  scheduleExit(0);
  return text ? recallPayload(text) : undefined;
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") runHookMain(main);
