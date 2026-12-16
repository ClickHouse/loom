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
//
// Imported by the prompt hooks only (hooks/loom-record.mjs,
// hooks/loom-session-switch.mjs): lib/session-switches.mjs is in the code
// hook's bundle and must not import this.

import { envSwitch, planeEnabled, resolveToken } from "./loom-client.mjs";
import { failedLine } from "./save-report.mjs";
import { briefEnabled, spokenAge } from "./session-brief.mjs";
import { briefHandOff, memoryHandOff, newWindowId } from "./session-handoff.mjs";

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

const DEPS = { memoryHandOff, briefHandOff, resolveToken };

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
  `Loom: nothing to save. Loom took this session's turns ${spokenAge(ageMs)} ago${Math.round(ageMs / 60_000) < FINDABLE_MINUTES ? "; they can take a minute to be findable" : ""}.`;
const FEW_LINE = "Loom: nothing to save yet; this session has fewer than 2 turns.";
const MEMORY_OFF_LINE = "Loom: session memory is off here, so nothing was saved.";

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

/**
 * Run `switched.action` (applyPromptSwitch's) for the hook payload `payload`
 * within `budgetMs`. Never throws.
 * @returns {Promise<ActionAnswer>}
 */
export async function runSwitchAction(
  switched,
  payload,
  { env = process.env, now = Date.now(), budgetMs = SWITCH_ACTION_MS, deps = DEPS } = {},
) {
  try {
    return await saveWindow(payload, { view: switched.view, env, now, deadline: Date.now() + budgetMs, deps });
  } catch {
    return answer(failedLine("plugin error"));
  }
}
