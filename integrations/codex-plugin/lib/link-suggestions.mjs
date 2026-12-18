// Loom's link and kind suggestions in a coding session: the count a Stop
// offers a review with, and the words the review list prints them in.
//
// The count is one `memory.suggestions {count_only, mine, since}`, asked by the
// prompt hook's detached copy (loom-namespace-health) at the session's first
// prompt, then at most every 10 minutes and only once a hand-off is 2 minutes
// old, so the suggestion pass of that capture has had time to run. A wiring
// that starts the hook at Stop only (Codex), or a Stop that finds an ask that
// died, asks at Stop. `since` is the person's last list in this namespace:
// what they listed is not offered again. The session's state ("suggest"):
//   {asked_at}                     an ask is at work, or died
//   {asked_at, read_at, waiting}   its answer
//   {..., unsupported: true}       the server does not serve suggestions to
//                                  this token: no more asks this session

import { entryKey, readEntry } from "./capture-review.mjs";
import { postBoundedResult, requestTimeoutMs } from "./loom-client.mjs";
import { handedOffAt } from "./session-handoff.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";

export const SUGGEST_STATE = "suggest";
export const COUNT_EVERY_MS = 10 * 60 * 1000;
export const AFTER_HANDOFF_MS = 2 * 60 * 1000;
const CONSUMER = "link-suggestions-stop";

export const readSuggestState = (sessionId) => readSessionState(SUGGEST_STATE, sessionId);

/** Merge `patch` into the session's state. */
export const writeSuggestState = (sessionId, patch) =>
  writeSessionState(SUGGEST_STATE, sessionId, { ...readSuggestState(sessionId), ...patch });

/** Whether this prompt's detached copy should read the count: no ask this
 *  session, or a hand-off at least 2 minutes old with the last ask at least
 *  10 minutes old. The last ask, not the last read: a server that does not
 *  answer is asked at most every 10 minutes too. */
export function countDue(state, handedOff, now = Date.now()) {
  if (!state.read_at && !state.asked_at) return true;
  if (state.unsupported) return false;
  const last = Math.max(state.read_at || 0, state.asked_at || 0);
  return Boolean(handedOff) && now - handedOff >= AFTER_HANDOFF_MS && now - last >= COUNT_EVERY_MS;
}

/** One `memory.suggestions` count of the person's own suggestions made since
 *  `since` (epoch ms; none: all). {waiting, read_at}; {waiting: 0, read_at,
 *  unsupported: true} on a 404 or 403; null on no answer. */
export async function readCount({ scope, token, serverUrl, since, post = postBoundedResult, now = Date.now() }) {
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    count_only: true,
    mine: true,
    ...(since ? { since: new Date(since).toISOString() } : {}),
    consumer: CONSUMER,
  };
  const res = await post("memory.suggestions", body, { token, serverUrl });
  if (res.status === 404 || res.status === 403) return { waiting: 0, read_at: now, unsupported: true };
  const answered = res.status >= 200 && res.status < 300 && res.body && typeof res.body === "object";
  return answered ? { waiting: Number(res.body.total) || 0, read_at: now } : null;
}

/** Stamp the ask, read the count and keep its answer in the session's state. */
async function askCount({ sessionId, scope, token, serverUrl, post, now }) {
  writeSuggestState(sessionId, { asked_at: now });
  const { listed_at: since } = readEntry(entryKey(serverUrl, scope.org, scope.namespace));
  const read = await readCount({ scope, token, serverUrl, since, post, now });
  if (read) writeSuggestState(sessionId, read);
  return read;
}

/** At a prompt (the detached copy): read the count when `countDue` says so.
 *  `scopeOf()` is the session's scope, looked up only then: it runs git. */
export async function countIfDue({ sessionId, scopeOf, token, serverUrl, post, now = Date.now() }) {
  if (!countDue(readSuggestState(sessionId), handedOffAt(sessionId), now)) return;
  const scope = scopeOf();
  if (scope && scope.namespace) await askCount({ sessionId, scope, token, serverUrl, post, now });
}

/** The count for this Stop, {waiting, read_at}: the stored one; or, when no
 *  ask was ever stamped (a wiring with no prompt copy) or the last ask is
 *  older than `overdueMs` with no read since (its copy died), a read made
 *  here. Twice the request bound: a live copy looks the checkout up and then
 *  answers or gives up inside one bound. */
export async function countAtStop({
  sessionId,
  scopeOf,
  token,
  serverUrl,
  post,
  now = Date.now(),
  overdueMs = 2 * requestTimeoutMs(),
}) {
  const state = readSuggestState(sessionId);
  const died = state.asked_at > (state.read_at || 0) && now - state.asked_at > overdueMs;
  if (state.asked_at && !died) return { waiting: Number(state.waiting) || 0, read_at: state.read_at || 0 };
  const scope = scopeOf();
  const read = scope && scope.namespace ? await askCount({ sessionId, scope, token, serverUrl, post, now }) : null;
  return read || { waiting: 0, read_at: 0 };
}

// --- words --------------------------------------------------------------------------

/** A link's relation as the chain read says it (server/memory/domain/chain_text.py). */
export const RELATION_WORDS = {
  depends_on: "rests on",
  derived_from: "comes from",
  supports: "supports",
  refutes: "refutes",
  tests: "tests",
};

/** A set-aside reason's words (server/memory/domain/record_kinds.py); `other`
 *  prints none, since its words are a member's note. */
export const REASON_WORDS = {
  priority: "priorities changed",
  constraint: "a constraint",
  scope: "out of scope",
  premise: "a premise changed",
};

/** The list's line for a `paused_reason`; any other value reads "Suggestions are paused." */
export const PAUSED_LINES = {
  cost_cap:
    "Suggestions are paused: this namespace's spend over the last 24 hours, by suggestions or other work, " +
    "has reached the limit for suggestions. They resume as that spend ages out; a namespace admin can raise " +
    "daily_cost_cap_usd.",
  off: "Suggestions are off here, for this namespace or for this deployment.",
};

/** The target's state on an item line: "(hypothesis, refuted)", else
 *  "(set aside: <words>)" or "(set aside)", else "". Refuted wins: a refuted
 *  premise is the stronger warning to whoever accepts. */
export function targetState(s) {
  if (s.target_status === "refuted") return "(hypothesis, refuted)";
  if (!s.target_set_aside) return "";
  const words = REASON_WORDS[s.target_set_aside];
  return words ? `(set aside: ${words})` : "(set aside)";
}
