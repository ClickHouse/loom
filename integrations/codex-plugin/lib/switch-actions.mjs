// What a `loom:` switch does beyond the session record. applyPromptSwitch
// (lib/session-switches.mjs) stays synchronous and makes no request; a switch
// that sends something comes back as its `action`, which the prompt hook runs
// here, within SWITCH_ACTION_MS, and answers with the lines it returns.
//
//   loom: save   hands the session's turns since the memory cursor to
//                extraction at once (memoryHandOff, trigger "save": no due
//                rule, inline, tagged save:<id>), then its brief window, as a
//                Stop would. The flusher writes what the save kept to the
//                session's notices file (lib/save-report.mjs), which a later
//                prompt reports.
//   loom: save "<text>"
//                writes that text as one memory the person said (memory.set,
//                no model call) under a key the text decides, so a resend
//                restates the same row, and answers with the key at once.
//
// Imported by the prompt hooks only (hooks/loom-record.mjs,
// hooks/loom-session-switch.mjs): lib/session-switches.mjs is in the code
// hook's bundle and must not import this.

import crypto from "node:crypto";

import { outcomeOf, reasonOf } from "./flush-job.mjs";
import {
  envSwitch,
  planeEnabled,
  postBoundedResult,
  redactSecrets,
  requestTimeoutMs,
  resolveScope,
  resolveToken,
} from "./loom-client.mjs";
import { sessionRunId } from "./run-hook.mjs";
import { failedLine } from "./save-report.mjs";
import { briefEnabled, spokenAge } from "./session-brief.mjs";
import { briefHandOff, memoryHandOff, newWindowId, workTags } from "./session-handoff.mjs";
import { captureTags } from "./session-memory.mjs";
import { REST_HELD } from "./session-switches.mjs";

/** The most a switch's action takes before the hook answers. */
export const SWITCH_ACTION_MS = 12_000;
/** The bound of a save's post: an inline extraction, under the proxy's and the model's timeouts. */
export const SAVE_TIMEOUT_MS = 120_000;
/** How long a save waits for another hand-off's memory lease. */
export const SAVE_LEASE_WAIT_MS = 2_000;
/** A save's requests name it, so its cost and use can be counted. */
export const SAVE_HEADERS = { "x-loom-hook-name": "loom-save" };
// From this age, in the whole minutes spokenAge prints, turns handed off are
// findable: the line stops saying they may not be yet.
const FINDABLE_MINUTES = 10;
// A verbatim save's key: its slug at most this long, then the hash, within 64 characters.
const SLUG_CHARS = 50;
// The quoted text a verbatim save's answer shows.
const HEAD_CHARS = 60;

const DEPS = { memoryHandOff, briefHandOff, resolveToken, post: postBoundedResult };

/** @typedef {{person: string, agent: string, startedId: string}} ActionAnswer
 *  `agent` "" gives the agent the person's line; `startedId` is the save a
 *  window save started on this prompt, which gets no line until a later one. */

const answer = (person, startedId = "") => ({ person, agent: "", startedId });

const startedLine = (r) =>
  r.offLeftOut
    ? `Loom: saving this session's last ${r.turns} turns now (off-the-record turns left out). Loom reports what was kept at your next prompt.`
    : `Loom: saving this session's last ${r.turns} turns now. Loom reports what was kept at your next prompt.`;

/** The line for a save with nothing new since a hand-off `ageMs` ago. */
const nothingLine = (ageMs) =>
  `Loom: nothing to save. Loom took this session's turns ${spokenAge(ageMs)} ago${Math.round(ageMs / 60_000) < FINDABLE_MINUTES ? "; they can take a minute to be findable" : ""}. To keep one sentence as written, type loom: save "<sentence>".`;
const FEW_LINE = "Loom: nothing to save yet; this session has fewer than 2 turns.";
const MEMORY_OFF_LINE = "Loom: session memory is off here, so nothing was saved.";
const SECRET_LINE = "Loom: that text looks like it holds a secret; nothing was kept.";

/** `promise`'s value, or undefined once `deadline` (epoch ms) has passed. */
async function within(promise, deadline) {
  let timer;
  const late = new Promise((resolve) => {
    timer = setTimeout(resolve, Math.max(0, deadline - Date.now()));
  });
  try {
    return await Promise.race([promise, late]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * The window form of `loom: save`: the memory hand-off, then
 * the brief's, whatever the first answered, since each has its own cursor and
 * bar. A busy brief lease skips the brief.
 * @returns {Promise<ActionAnswer>}
 */
export async function saveWindow(payload, { view, env, now, deadline, deps }) {
  if (!planeEnabled("memory", env) || !envSwitch("LOOM_SESSION_MEMORY", true, env) || !deps.resolveToken()) {
    return answer(MEMORY_OFF_LINE);
  }
  const id = newWindowId();
  const r = await within(
    deps.memoryHandOff("save", payload, {
      view,
      id,
      extraTags: [`save:${id}`],
      defer: false,
      timeoutMs: SAVE_TIMEOUT_MS,
      headers: SAVE_HEADERS,
      leaseWaitMs: SAVE_LEASE_WAIT_MS,
    }),
    deadline,
  );
  if (briefEnabled(env) && Date.now() < deadline) {
    await within(deps.briefHandOff("save", payload, { view, headers: SAVE_HEADERS }), deadline);
  }
  if (r?.status === "sent") return answer(startedLine(r), r.id);
  // Another hand-off holds the lease: it is sending these turns, since its start.
  if (r?.status === "busy") return answer(nothingLine(now - (r.busySince ?? now)));
  // Too little since the cursor: "too few turns" only where no hand-off ever ran.
  if (r?.status === "nothing") return answer(r.lastAt ? nothingLine(now - r.lastAt) : FEW_LINE);
  // A spawn that failed, or a hand-off still running at the deadline.
  return answer(failedLine("could not start the hand-off"));
}

/** The key of a verbatim save: `said_<slug>_<8 hex>`, or `said_<8 hex>` for
 *  a text with no ASCII letter or digit. The slug is the text's [a-z0-9]+
 *  words, lowercased, joined by "_" and cut to SLUG_CHARS with no trailing
 *  "_"; the hex is the start of sha1(`org|namespace|text`), so the same text
 *  sent again in one namespace restates the same row. */
export function verbatimKey(org, namespace, text) {
  const slug = (text.toLowerCase().match(/[a-z0-9]+/g) ?? []).join("_").slice(0, SLUG_CHARS).replace(/_$/, "");
  const hex = crypto.createHash("sha1").update(`${org}|${namespace}|${text}`).digest("hex").slice(0, 8);
  return slug ? `said_${slug}_${hex}` : `said_${hex}`;
}

/** `text`'s first HEAD_CHARS characters, with "…" only when it was cut. */
function headOf(text) {
  const chars = [...text];
  return chars.length > HEAD_CHARS ? `${chars.slice(0, HEAD_CHARS).join("")}…` : text;
}

/** The person's line for a verbatim save's memory.set answer `res`. */
function verbatimLine(res, text, key) {
  const outcome = outcomeOf(res);
  if (outcome === "refused") return `Loom: not kept: ${reasonOf(res)}.`;
  // An unknown outcome may have kept it: a resend restates the same key.
  if (outcome !== "ok") return "Loom could not reach the server; nothing was kept. Send it again.";
  const kept = res.body.memory_key || key;
  // A merge wrote nothing, and the row that holds the text may be another writer's: no delete offered.
  if (res.body.noop) return `Loom already holds this as ${res.body.merged_into_key || kept}; nothing new was kept.`;
  const review =
    res.body.status === "proposed" || (res.body.advisories ?? []).some((a) => String(a).startsWith("review_required:"));
  return `Loom kept: "${headOf(text)}" (${kept})${review ? "; it waits for review" : ""}. Not meant? Ask the agent to delete ${kept}.`;
}

/**
 * The verbatim form of `loom: save`: `sw.text` as one memory the person
 * said, tagged as this session's captures are, with no model call. A text
 * with a secret in it is not sent. LOOM_SESSION_MEMORY=off does not stop it:
 * the person writes it, it is no capture.
 * @returns {Promise<ActionAnswer>}
 */
export async function saveVerbatim(payload, sw, { view, env, deadline, deps }) {
  const token = deps.resolveToken();
  if (!planeEnabled("memory", env) || !token) return answer(MEMORY_OFF_LINE);
  const { text } = sw;
  if (redactSecrets(text, token) !== text) return answer(SECRET_LINE);
  const scope = resolveScope(payload.cwd);
  const key = verbatimKey(scope.org, scope.namespace, text);
  const sid = String(payload.session_id ?? "").trim();
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    ...(sid && { session_id: sid, run_id: sessionRunId(sid) }),
    memory_key: key,
    value: text,
    memory_type: "semantic",
    tags: [
      ...captureTags(scope, payload, { token }),
      ...workTags(view, scope),
      "source_role:user",
      `save:${newWindowId()}`,
    ],
  };
  const res = await deps.post("memory.set", body, {
    token,
    timeoutMs: Math.min(requestTimeoutMs(), deadline - Date.now()),
    headers: SAVE_HEADERS,
  });
  return answer(verbatimLine(res, text, key));
}

/**
 * Run `switched.action` (applyPromptSwitch's) for the hook payload `payload`
 * within `budgetMs`. Never throws. A verbatim save's line with more lines
 * after it ends with REST_HELD: its prompt is not run.
 * @returns {Promise<ActionAnswer>}
 */
export async function runSwitchAction(
  switched,
  payload,
  { env = process.env, now = Date.now(), budgetMs = SWITCH_ACTION_MS, deps = DEPS } = {},
) {
  const sw = switched.action?.sw ?? {};
  const verbatim = sw.mode === "verbatim";
  const held = verbatim && sw.rest ? REST_HELD : "";
  const opts = { view: switched.view, env, now, deadline: Date.now() + budgetMs, deps };
  try {
    const a = verbatim ? await saveVerbatim(payload, sw, opts) : await saveWindow(payload, opts);
    return { ...a, person: a.person + held };
  } catch {
    return answer((verbatim ? "Loom: not kept: plugin error." : failedLine("plugin error")) + held);
  }
}
