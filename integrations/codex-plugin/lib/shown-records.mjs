// The records each agent context of a session was shown, so that a later recall does
// not print one again: the main thread's under "", a subagent's under its `agent_id`.
// The log (session-log.mjs) holds citations, never a record's text. A compaction drops
// the records from the context, so it empties the list (hooks/loom-file-context.mjs).
//
// A line is {t, a: agentId, by, c: [citation]}, or {t, cleared: true}, the first line
// after a compaction.

import { appendLog, readLog, restartLog } from "./session-log.mjs";

const KIND = "shown-records";
/** How many records one agent context's list holds: renderRecall's SEEN_CAP. */
export const SHOWN_MAX = 60;

/** The citations of the records `agentId` was shown since the last compaction, each
 *  once, the last SHOWN_MAX, newest last. `by`: only those this kind of recall showed. */
export function shown(sessionId, agentId = "", { by } = {}) {
  const cites = new Set();
  for (const line of readLog(KIND, sessionId)) {
    if (line.a !== agentId || (by && line.by !== by) || !Array.isArray(line.c)) continue;
    for (const cite of line.c) {
      cites.delete(cite); // shown again: its newest place counts
      cites.add(cite);
    }
  }
  return [...cites].slice(-SHOWN_MAX);
}

/** Note that `agentId` was shown the records `cites`; `by` names the kind of recall. */
export function addShown(sessionId, agentId = "", cites = [], { by = "recall" } = {}) {
  if (cites.length) appendLog(KIND, sessionId, { t: Date.now(), a: agentId, by, c: cites });
}

/** Forget what every agent context of the session was shown. */
export function clearShown(sessionId) {
  restartLog(KIND, sessionId, { t: Date.now(), cleared: true });
}

/** When the session's last compaction emptied the list, in ms; 0 for never. */
export function compactedAt(sessionId) {
  return readLog(KIND, sessionId).findLast((line) => line.cleared)?.t ?? 0;
}
