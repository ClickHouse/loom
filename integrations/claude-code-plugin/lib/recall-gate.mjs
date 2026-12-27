// Whether a hook may read memory for its event, and what the session's automatic recall
// did. The start, prompt, subagent, error and file hooks ask `mayRecall` before they read,
// and loom-pr-offer, which runs in every mode, asks `memoryFree` and `recallArm` alone.
//
// The session's log (lib/session-log.mjs) holds times, counts and words of this file, never
// text of a prompt or a memory. A line is one of:
//   {t, e: "call", k: kind, a: 1 | 0}   a hook's requests for memory, answered or not
//   {t, e: "added", k: kind, n: notes}  the records it put in the context
//   {t, e: "silent", w: why}            a prompt that got no memory (SILENT_WORDS)
//   {t, e: "start"}                     the session began, in a client that names each subagent
//   {t, e: "subagent"}                  a subagent started, whether or not it got memory
import { agentMode, envSwitch, planeEnabled, promptContextOn, redactSecrets, resolveToken } from "./loom-client.mjs";
import { recallArm } from "./recall-labels.mjs";
import { runLabelHeaders } from "./run-citation.mjs";
import { runLedgerEnabled } from "./run-hook.mjs";
import { appendLog, readLog } from "./session-log.mjs";
import { noRecallNow, offView } from "./session-switches.mjs";

const LOG = "recall-gate";
/** The unanswered calls in a row that pause the session's recall, and for how long. */
export const PAUSE_AFTER = 2;
export const PAUSE_MS = 10 * 60 * 1000;
/** The characters of a cause the server keeps (`CAUSE_CHARS`, server/core/recall_labels.py). */
const CAUSE_CHARS = 80;
/** The latest pauses a run's record names. */
const RECORD_PAUSES = 20;

/** The subagent types that get no memory from the hooks, in lower case, or `all`:
 *  LOOM_NO_RECALL_AGENTS, else the `no_recall_agents` option. A blank variable is
 *  unset; one that names no real type, such as `none`, clears the option. */
export function noRecallAgents(env = process.env) {
  const listed =
    String(env.LOOM_NO_RECALL_AGENTS ?? "").trim() || String(env.CLAUDE_PLUGIN_OPTION_NO_RECALL_AGENTS ?? "");
  return new Set(
    listed
      .split(",")
      .map((type) => type.trim().toLowerCase())
      .filter(Boolean),
  );
}

/** Whether the payload is of a subagent that `noRecallAgents` names: one with an
 *  `agent_id`, or of the `kind` `subagent`, its start. A main thread started as an agent
 *  type has `agent_type` and no `agent_id`: it keeps its memory. */
export function memoryFree(payload, env = process.env, kind = "") {
  if (kind !== "subagent" && !payload.agent_id) return false;
  const types = noRecallAgents(env);
  return types.has("all") || types.has(String(payload.agent_type ?? "").toLowerCase());
}

/** The first reason that keeps the hook from asking, "" for none. */
function silence({ env, payload, kind, view, now }) {
  if (!planeEnabled("memory", env)) return "plane";
  if (view.off) return "off_record";
  const event = kind === "prompt" || kind === "topic" ? "UserPromptSubmit" : payload.hook_event_name;
  if (kind !== "start" && noRecallNow(payload, view, event)) return "no_recall";
  // The primer and a file's memory have switches of their own.
  if (kind !== "start" && kind !== "file" && !promptContextOn(env)) return "context_off";
  if (memoryFree(payload, env, kind)) return "agent";
  if (recallArm(env, payload.session_id) === "holdout") return "holdout";
  return recallCounts(payload.session_id, now).pausedUntil ? "paused" : "";
}

/** Whether the hook that handles `payload` may read memory, `{ ok, why }`. `kind` is what
 *  the memory would answer: `start`, `prompt`, `topic`, `error`, `file` or `subagent`. `why`
 *  is "" with `ok`, else `plane` (the mode runs no memory), `off_record`, `no_recall`
 *  (`loom: no-recall`), `context_off` (`prompt_context` off), `agent` (`noRecallAgents`),
 *  `holdout` (recallArm) or `paused` (the server did not answer, PAUSE_AFTER).
 *  The hook judges the switch of its own reads, such as `prompt_recall`. */
export function mayRecall({ env = process.env, payload, kind, view = offView(payload, { env }), now = Date.now() }) {
  const why = silence({ env, payload, kind, view, now });
  return { ok: !why, why };
}

/** lib/likely-used.mjs, where the memories the session likely used are noted for the run's
 *  close to report; null with LOOM_LIKELY_USED=off, and where the mode, the ledger's switch
 *  or a missing credential leaves no memory or no run. */
export async function likelyUsedLib() {
  const on =
    envSwitch("LOOM_LIKELY_USED", true) &&
    planeEnabled("memory") &&
    planeEnabled("ledger") &&
    runLedgerEnabled() &&
    (agentMode() || resolveToken());
  return on ? import("./likely-used.mjs") : null;
}

/** Whether the server answered a hook's requests, `results` being postBoundedResult's: true
 *  when one got an HTTP status, an error's too, or an answer the session rule withheld
 *  (PROTECTION_UNKEPT), false when none did, null when none was sent (no token, off the
 *  record, the session rule). */
export function answeredCall(...results) {
  if (results.some((res) => res.status > 0 || res.code === "PROTECTION_UNKEPT")) return true;
  return results.some((res) => !["NO_TOKEN", "OFF_RECORD", "SESSION_PROTECTED"].includes(res.code)) ? false : null;
}

/** Note a hook's requests for memory as one call, `answered` as answeredCall says. */
export function noteCall(sessionId, { kind, answered }) {
  if (answered !== null) appendLog(LOG, sessionId, { t: Date.now(), e: "call", k: kind, a: answered ? 1 : 0 });
}

/** Note that a hook put `notes` records in the context. */
export function noteAdded(sessionId, { kind, notes }) {
  if (notes) appendLog(LOG, sessionId, { t: Date.now(), e: "added", k: kind, n: notes });
}

/** Note that a prompt got no memory, `why` being a key of SILENT_WORDS; "" notes nothing. */
export function noteSilent(sessionId, why) {
  if (why) appendLog(LOG, sessionId, { t: Date.now(), e: "silent", w: why });
}

/** Note that the session began, in a client that starts a hook for every subagent: from
 *  here on, no subagent noted means that none started. */
export function noteStart(sessionId) {
  appendLog(LOG, sessionId, { t: Date.now(), e: "start" });
}

/** Note that a subagent started. */
export function noteSubagent(sessionId) {
  appendLog(LOG, sessionId, { t: Date.now(), e: "subagent" });
}

/** What the session's recall did, from its log: `notes` added, `calls` made, `errors`
 *  looked up, prompts `silent` by reason, and its `pauses`, [from, to] each. A pause
 *  starts at the PAUSE_AFTER-th unanswered call in a row and at each one after it, lasts
 *  PAUSE_MS and ends early with an answer. `pausedUntil` is the end of the pause `now`
 *  is in, else 0. `subagents` is how many started, null when the log cannot tell. All of
 *  it counts from `since`, the time of the log's first line, 0 for no line. */
export function recallCounts(sessionId, now = Date.now()) {
  const log = readLog(LOG, sessionId);
  const counts = { since: log[0]?.t ?? 0, notes: 0, calls: 0, errors: 0, silent: {}, pauses: [], pausedUntil: 0 };
  counts.subagents = log[0]?.e === "start" ? 0 : null;
  let misses = 0;
  for (const { t, e, k, a, n, w } of log) {
    if (e === "silent") counts.silent[w] = (counts.silent[w] ?? 0) + 1;
    else if (e === "added") counts.notes += n;
    else if (e === "subagent") counts.subagents = (counts.subagents ?? 0) + 1;
    if (e !== "call") continue;
    counts.calls += 1;
    if (k === "error" && a) counts.errors += 1;
    misses = a ? 0 : misses + 1;
    const open = counts.pauses.findLast(([, to]) => to > t);
    if (a && open) open[1] = t;
    else if (misses >= PAUSE_AFTER && !open) counts.pauses.push([t, t + PAUSE_MS]);
  }
  const until = counts.pauses.at(-1)?.[1] ?? 0;
  return { ...counts, pausedUntil: until > now ? until : 0 };
}

/** What a run's close says of its session's recall, in the run's metadata: `recall_gate`,
 *  the counts since the log's first line with the last RECORD_PAUSES pauses, none for an
 *  empty log, and `subagents`. The server merges the metadata, so an unknown number goes
 *  as null: left out, it would keep an earlier close's. */
export function recallRecord(sessionId) {
  const { since, notes, calls, errors, silent, pauses, subagents } = recallCounts(sessionId);
  const gate = { v: 1, since, notes, calls, errors, silent, pauses: pauses.slice(-RECORD_PAUSES) };
  return { ...(since ? { recall_gate: gate } : {}), subagents };
}

/** Why a prompt got no memory, in the status's words. An HTTP error is `no_answer` here,
 *  while the pause counts it as an answer. */
const SILENT_WORDS = {
  same_topic: "on the same topic",
  not_confident: "not confident",
  limit: "past the limit",
  asked: "after 8 lookups",
  too_soon: "too soon after the last recall",
  nothing_new: "with nothing new to add",
  no_task: "with nothing to look up",
  paused: "during a pause",
  no_answer: "without a usable answer",
};

const counted = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
/** `ms` as the local time of day, `HH:MM`. */
const clock = (ms) => new Date(ms).toTimeString().slice(0, 5);

/** recallCounts' answer as the status prints it, "" for a session with no recall. */
export function recallLine({ notes, calls, errors, silent, pauses, pausedUntil }) {
  // The most frequent reason first; the sort keeps SILENT_WORDS' order between equal ones.
  const reasons = Object.keys(SILENT_WORDS)
    .filter((why) => silent[why])
    .sort((a, b) => silent[b] - silent[a]);
  if (!calls && !reasons.length) return "";
  const parts = [`${counted(notes, "note")} added`];
  if (errors) parts.push(`${counted(errors, "error")} looked up`);
  if (reasons.length) {
    const prompts = reasons.reduce((sum, why) => sum + silent[why], 0);
    const words = reasons.map((why) => `${silent[why]} ${SILENT_WORDS[why]}`).join(", ");
    parts.push(`${counted(prompts, "prompt")} silent (${words})`);
  }
  if (pauses.length) {
    const [from, to] = pauses.at(-1);
    const times = pauses.length > 1 ? `${pauses.length} times, last ` : "";
    const span = pausedUntil ? `until ${clock(pausedUntil)}` : `${clock(from)} to ${clock(to)}`;
    parts.push(`paused ${times}${span} (server did not answer)`);
  }
  return `Recall this session: ${parts.join(", ")}.`;
}

/** The headers of a hook's request for memory: the run the session's hook writes cite,
 *  so what the read served labels them, else the session's own (runLabelHeaders); what
 *  started the recall (`trigger`, a word of RECALL_TRIGGERS in
 *  server/core/recall_labels.py), labels of its ledger row and never a filter; its
 *  `cause`, the end of a file's path in the checkout or a failed command's program and
 *  subcommand, when no part of it is a secret and a header can carry it; and every
 *  repository the checkout answers to (`repoIds`, checkoutRepoIds), by which a pack
 *  leaves out another repository's memories. */
export function recallHeaders(payload, { trigger, cause = "", repoIds = [] }) {
  // Judged whole: a cut could leave the end of a secret that no pattern knows.
  const end = redactSecrets(cause) === cause ? cause.slice(-CAUSE_CHARS) : "";
  return {
    ...runLabelHeaders(payload.session_id),
    "x-loom-recall-trigger": trigger,
    ...(/^[ -~]+$/.test(end) ? { "x-loom-recall-cause": end } : {}),
    ...(repoIds.length ? { "x-loom-repo-ids": repoIds.map((id) => `repo:${id}`).join(",") } : {}),
  };
}
