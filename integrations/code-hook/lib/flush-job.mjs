// Detached delivery. A write the host must not wait for (a Stop's
// conversation appends, sent one at a time; a brief revision that runs a
// model) is written to a job file and handed to hooks/loom-flush.mjs, spawned
// detached and unref'd: the hook exits at once and the flusher outlives it.
//
// Job shapes (the flusher's contract):
//   { appends: [<conversation.append body>], cursorPath, advanceTo }
//       sent one at a time, in transcript order (appendInOrder); the flusher
//       moves the cursor to advanceTo only when every append landed or was
//       refused for good (turnRefused, passed over with the later turns still
//       sent), or the server refused them for want of a run (below)
//   { posts: [{ op, body, headers? }] }
//       any wire op, no cursor; `headers` are added to that request alone. With
//       no cursor to put back (a session's last window), a post the server
//       refused for now (retryAfterMs) goes again after the wait it names
//   { posts, cursorPath, advanceTo, rollbackTo, lease?, notice?, report? }
//       the sender already moved the cursor. A post the server refused or
//       never got restores rollbackTo; one whose outcome is unknown keeps the
//       moved cursor and is not resent (outcomeOf). `lease` ({path, id}) is
//       the sender's cursor lease (lib/cursor-lease.mjs), released once the
//       cursor is settled. `notice` ({path, id}) names the session's notices
//       file (lib/save-report.mjs) and the window, whose deferred reply's
//       queue id goes there. `report` (reportFor) makes the window a save:
//       one that would overtake this session's window still in the queue is
//       posted deferred, behind it (savePending), and once the cursor is
//       settled, the flusher learns what the save kept and writes that there
//       too (runReport).
//   any of these with derivation ({session_id, cause, why?}, derivationOf)
//       the session whose writes these are and why a body that cites no run
//       cites none (runCitation, lib/run-citation.mjs). Every post and append goes
//       through sendCited (appends through appendCited, as the conversation
//       hook's own sends do when no flusher starts): one whose cited run the
//       server has no record of (`derivation_unknown`) goes once more without
//       it, and one the server refuses for want of a run
//       (`derivation_required` naming label_person_writes) is final in every
//       job: its cursor is moved past it (no rollback; appends advance) and it
//       is never resent. With `derivation` both are noted for the session.
//   { held: true }
//       nothing of its own. After any job the flusher resends the writes
//       held for an unreadable record that are due (resendHeld): a post the
//       server holds so (heldFor, lib/held-writes.mjs), a memory window's
//       included, is kept whole, as the last request carried it, with the
//       job's derivation, and its cursor is not rolled back, so the window is
//       never read again from the transcript. A post of an op its session
//       holds an earlier write of is held behind it, unsent, and its cursor
//       stays too.
//
// hooks/loom-record.mjs hands a whole hook payload to a detached copy of
// itself the same way (spawnDetached). That file is not a flusher job: the
// launcher replays it, and the flusher would find nothing in it to send.
//
// A flusher job is named loom-flush-<ms>-<pid>.json and a handed-off payload
// loom-record-<Event>-<ms>-<pid>.json; the client status check counts the
// ones older than ten minutes as stranded.

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { automaticPerItemSetting } from "./automatic-reads.mjs";
import { releaseLease } from "./cursor-lease.mjs";
import { claimHeld, dueHeld, heldFor, heldMayGo, heldWaitMs, refusedForNow, settleHeld } from "./held-writes.mjs";
import { hookClient } from "./hook-client.mjs";
import { loomConfig, redactSecrets } from "./loom-client.mjs";
import { sendCited } from "./run-citation.mjs";
import {
  LIST_POLL_MS,
  ORDER_WINDOW_MS,
  QUEUE_IDS_MAX,
  REPORT_REQUEST_MS,
  STATUS_POLL_MS,
  appendNotice,
  asideKeys,
  keptHomes,
  keptOf,
  queuedSince,
  readNoticeFile,
} from "./save-report.mjs";
import { writePrivateFile } from "./tmp-state.mjs";

const FLUSHER = fileURLToPath(new URL("../hooks/loom-flush.mjs", import.meta.url));

let lastStamp = 0;

/**
 * `<tmp>/loom-<kind>-<ms>-<pid>.json`. `ms` is the time, or one past the last
 * stamp this process took: the scripts hooks/loom-record.mjs runs dispatch
 * from one process, and two jobs of one millisecond would share a file.
 */
export function jobPath(kind, tmp = os.tmpdir()) {
  lastStamp = Math.max(Date.now(), lastStamp + 1);
  return path.join(tmp, `loom-${kind}-${lastStamp}-${process.pid}.json`);
}

/**
 * Write `text` to a new job file of `kind` and start `node <argv> <job file>`
 * detached: in its own session with no inherited stdio, so it outlives the
 * hook and the host process, though not a machine or container that goes
 * with the host. True when it was started; false (job file removed)
 * otherwise.
 */
export function spawnDetached(argv, text, { kind = "flush", env = process.env, spawnImpl = spawn, tmp } = {}) {
  const file = jobPath(kind, tmp);
  try {
    // The job carries session text: owner-only, like the other tmp state.
    writePrivateFile(file, text);
  } catch {
    return false;
  }
  try {
    const child = spawnImpl(process.execPath, [...argv, file], {
      detached: true,
      stdio: "ignore",
      // A detached child on Windows gets its own console unless hidden: no
      // window flashes per Stop.
      windowsHide: true,
      env,
    });
    // A spawn failure arrives as an 'error' event; unheard, it would crash the hook.
    child.on("error", () => {});
    child.unref();
    return true;
  } catch {
    try {
      fs.unlinkSync(file);
    } catch {
      /* already gone */
    }
    return false;
  }
}

/** Hand `job` to the flusher, whose requests are bounded by `timeoutMs`
 *  (spawnDetached's result). The flusher is told the hook's client, which its
 *  arguments do not name. */
export function dispatchFlush(job, { timeoutMs = 15000, spawnImpl = spawn, tmp } = {}) {
  const env = { ...process.env, LOOM_HOOK_TIMEOUT_MS: String(timeoutMs), LOOM_CLIENT: hookClient() };
  return spawnDetached([FLUSHER], JSON.stringify(job), { env, spawnImpl, tmp });
}

/**
 * Post `appends` to conversation.append one at a time, in transcript order,
 * and resolve to the replies of those that landed. The server stamps a turn
 * when its append arrives, and appends sent side by side can arrive out of
 * order: a reply stamped before its own prompt. The first failure ends the
 * batch, so the next Stop's re-send never lands a later turn before an
 * earlier one. No append starts after `startBy` (epoch ms).
 */
export async function appendInOrder(appends, post, startBy = Infinity) {
  const replies = [];
  for (const append of appends) {
    if (Date.now() >= startBy) break;
    let reply = null;
    try {
      reply = await post("conversation.append", append);
    } catch {
      // A post that throws failed, like one that answers null.
    }
    if (!reply) break;
    replies.push(reply);
  }
  return replies;
}

/** A job's `derivation` (derivationOf) as sendCited takes it: the session and why its
 *  bodies that cite no run cite none, {sid, noRun}. */
function citingOf(derivation) {
  const { session_id: sid = "", cause = "", why = "" } = derivation ?? {};
  return { sid, noRun: { cause, why } };
}

// The 422 reasons that refuse one turn's append for good: a resend is refused again.
const TURN_REFUSALS = new Set(["per_item_label_over_limit", "label_too_wide", "person_entry_user"]);

/** Whether `res` refuses one turn for good: the server cannot store the label the
 *  turn's item reads call for (422 TURN_REFUSALS), or the run those reads were
 *  recorded under lost some (503 `derivation_pending` that is not retryable). */
export function turnRefused(res) {
  const detail = res?.body?.detail;
  if (res?.status === 422) return detail?.code === "VALIDATION_FAILED" && TURN_REFUSALS.has(detail.reason);
  return res?.status === 503 && detail?.reason === "derivation_pending" && detail.retryable === false;
}

/** appendInOrder with each append sent through sendCited (lib/run-citation.mjs) for the
 *  session `derivation` names (derivationOf), `post(op, body)` answering a WireResult.
 *  Resolves to {replies, refused}, `refused` when the server refused an append for want
 *  of a run. A turn refused for good (turnRefused) is passed over, its reply
 *  `{stored: false, reason}`, and the later turns are still sent. */
export async function appendCited(appends, post, derivation, startBy = Infinity) {
  const { sid, noRun } = citingOf(derivation);
  let refused = false;
  const replies = await appendInOrder(
    appends,
    async (op, body) => {
      const answer = await sendCited(post, op, body, sid, noRun);
      refused ||= answer.refused;
      if (turnRefused(answer.res)) return { stored: false, reason: answer.res.body.detail.reason };
      return bodyOf(answer.res);
    },
    startBy,
  );
  return { replies, refused };
}

/** @typedef {"ok"|"refused"|"unreached"|"unknown"} Outcome
 *  @typedef {{status: number, body: any, error?: string, code?: string}} WireResult */

/** Failure codes of a request that never reached the server: a connect that
 *  failed (refused, or a host or network unreachable or down), a failed name
 *  lookup, a send the off-record gate or the session rule held, no token, a
 *  post that threw before sending (an invalid endpoint), a resend's post left
 *  unsent because it could not end before the flusher's exit, or a server URL
 *  or header Node refused before opening a connection (a base URL with no
 *  scheme, a header value with a newline or none). */
export const UNREACHED_CODES = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "ENETUNREACH",
  "EHOSTUNREACH",
  "ENETDOWN",
  "EHOSTDOWN",
  "OFF_RECORD",
  "SESSION_PROTECTED",
  "NO_TOKEN",
  "CLIENT_ERROR",
  "TOO_LATE",
  "ERR_INVALID_URL",
  "ERR_INVALID_PROTOCOL",
  "ERR_INVALID_CHAR",
  "ERR_INVALID_HTTP_TOKEN",
  "ERR_HTTP_INVALID_HEADER_VALUE",
]);
// A TLS handshake that failed: nothing was sent.
const TLS_FAILURE_RE = /^(CERT_|ERR_TLS_|ERR_SSL_)|SELF_SIGNED|UNABLE_TO_(VERIFY|GET)/;

/**
 * What a post's answer says about the request:
 *   ok        2xx with a JSON body
 *   refused   the server answered without keeping it: any 4xx (429 too), a 3xx
 *             (never followed), or a 5xx with a Loom error body that does not
 *             say the outcome is unknown
 *   unreached no request reached the server (UNREACHED_CODES, a TLS failure)
 *   unknown   it may have been kept: a 2xx whose body was cut off, a 5xx
 *             without a Loom error body (a proxy may have forwarded it), a
 *             queue that could not confirm it (EXTRACTION_QUEUE_UNAVAILABLE),
 *             `outcome_unknown`, and every other failure with no answer
 *             (a reset; a timeout, one whose connect never completed too,
 *             so a server whose packets are dropped loses every window
 *             until it answers again)
 * @param {WireResult} res
 * @returns {Outcome}
 */
export function outcomeOf(res) {
  const status = Number(res?.status) || 0;
  const body = res?.body;
  if (status >= 200 && status < 300) return body !== null && typeof body === "object" ? "ok" : "unknown";
  if (status >= 500) {
    const detail = body?.detail;
    if (detail?.code === "EXTRACTION_QUEUE_UNAVAILABLE" || detail?.outcome_unknown === true) return "unknown";
    return typeof detail?.code === "string" ? "refused" : "unknown";
  }
  if (status > 0) return "refused";
  const code = String(res?.code ?? "");
  return UNREACHED_CODES.has(code) || TLS_FAILURE_RE.test(code) ? "unreached" : "unknown";
}

/** The wait (ms) before a request the server refused for now can pass: a 503 whose Loom
 *  error body names `retry_after_s` and does not mark it final (`retryable: false`), such
 *  as an earlier window still queued for the session (`windows_queued`), reads not yet
 *  recorded (`derivation_pending`) or a rollout under way (`rollout_incomplete`); null for
 *  any other answer. */
export function retryAfterMs(res) {
  const detail = res?.body?.detail;
  const seconds = Number(detail?.retry_after_s);
  return res?.status === 503 && detail?.retryable !== false && seconds > 0 ? seconds * 1000 : null;
}

/** `send(p)` again after each wait its answer names (retryAfterMs) that ends by
 *  `resendBy` (epoch ms); resolves to the last answer. */
async function resendRefused(send, p, { resendBy, now, sleep }) {
  for (;;) {
    const answer = await send(p);
    const wait = retryAfterMs(answer.res);
    if (wait === null || now() + wait > resendBy) return answer;
    await sleep(wait);
  }
}

/** The body of an `ok` answer, else null. */
export function bodyOf(res) {
  return outcomeOf(res) === "ok" ? res.body : null;
}

const REASON_CHARS = 120;

/** Why a refused or unreached post failed, in words the person reads:
 *  redacted, on one line, at most 120 characters. */
export function reasonOf(res) {
  const code = String(res?.code ?? "");
  if (code === "NO_TOKEN") return "no Loom token";
  if (code === "OFF_RECORD") return "off the record";
  if (code === "SESSION_PROTECTED") return "this session keeps nothing automatically";
  if (outcomeOf(res) === "unreached") return "could not reach the server";
  const status = Number(res?.status) || 0;
  if (status === 429) return "too many requests";
  const detail = res?.body?.detail;
  const said = (typeof detail === "string" ? detail : detail?.message || detail?.code) || `HTTP ${status}`;
  return [...redactSecrets(String(said)).replace(/\s+/g, " ").trim()].slice(0, REASON_CHARS).join("");
}

/** The answer of a post that threw before it was sent. */
const CLIENT_ERROR = { status: 0, body: null, code: "CLIENT_ERROR" };
/** The answer of a resend's post left unsent because it could not end before the
 *  flusher's exit (resendHeld's `startBy`). */
const TOO_LATE = { status: 0, body: null, code: "TOO_LATE" };
/** The answer of a post held behind an earlier write of its op, unsent: kept to go
 *  in its turn, so its outcome is unknown and its cursor stays. */
const HELD_BEHIND = { status: 0, body: null, code: "HELD_BEHIND" };

const isPathId = (v) => typeof v?.path === "string" && typeof v.id === "string";

/**
 * Deliver one job; the flusher's policy, with its I/O injected:
 *   post(op, body, headers, timeoutMs) → a WireResult
 *   cursor.read(path)       → the cursor file's text ("" when missing)
 *   cursor.write(path, n)
 *   release(path, id)       — removes the job's cursor lease
 *   noteRecording(appends, replies) — what the replies said about recording
 *   hold(op, body, {headers, derivation, res}) — keeps a post, with the job's
 *                             derivation, that the server held for an
 *                             unreadable record, with the answer `res` that
 *                             held it, or that is held behind an earlier
 *                             write, unsent (`res` null; holdWrite); true when
 *                             kept
 *   waiting(op, session)    — whether the session holds an earlier write of op
 *                             (heldAhead)
 *   appendsStartBy          — epoch ms after which no append starts
 *   resendBy                — epoch ms by which a resend's wait must end (resendRefused)
 * Returns { postsOk, appendsOk, outcomes, results }: each post's Outcome and answer.
 */
export async function runFlushJob(
  input,
  {
    post,
    cursor,
    release = releaseLease,
    noteRecording = () => {},
    hold = () => false,
    waiting = () => false,
    appendsStartBy = Infinity,
    resendBy = 0,
    now = Date.now,
    sleep = delay,
  },
) {
  const job = input && typeof input === "object" ? input : {};
  const appends = Array.isArray(job.appends) ? job.appends : [];
  const posts = (Array.isArray(job.posts) ? job.posts : []).filter((p) => p && typeof p.op === "string" && p.body);
  // Extracted inline, a save would land before this session's earlier window
  // still in the queue, whose facts it may restate or update.
  if (posts.length && (await savePending(job, post))) posts[0].body.defer = true;
  const { sid, noRun } = citingOf(job.derivation);
  // Sent ahead of the session's earlier held write of its op, a post would land
  // first: it is held behind it, unsent, and goes in its turn (resendHeld). One
  // that cannot be kept goes now.
  const holding = (p, res = null) => ({ headers: p.headers ?? null, derivation: job.derivation ?? null, res });
  const behind = posts.map((p) => waiting(p.op, sid) && Boolean(hold(p.op, p.body, holding(p))));
  const send = (p) => sendCited((op, body) => post(op, body, p.headers), p.op, p.body, sid, noRun);
  // A job with no cursor has nothing to put back, so a refused post would be lost: one
  // refused for now goes again once the server's wait is over.
  const deliver = job.cursorPath ? send : (p) => resendRefused(send, p, { resendBy, now, sleep });
  const sent = await Promise.allSettled(
    posts.map((p, i) => (behind[i] ? { res: HELD_BEHIND, refused: false } : deliver(p))),
  );
  const results = sent.map((r) => (r.status === "fulfilled" ? r.value.res : CLIENT_ERROR));
  const outcomes = results.map(outcomeOf);
  // A post held for an unreadable record goes again as it was sent (resendHeld).
  const held = sent.map(
    (r, i) =>
      behind[i] || (heldFor(results[i]) && Boolean(hold(posts[i].op, r.value.sent, holding(posts[i], results[i])))),
  );
  const postsOk = outcomes.length > 0 && outcomes.every((o) => o === "ok");
  // A deferred window's queue id, for its save's report and for a later save
  // that must not overtake it.
  const queueId = bodyOf(results[0])?.queue_id;
  if (isPathId(job.notice) && typeof queueId === "string" && queueId) {
    appendNotice(job.notice.path, { e: "queued", id: job.notice.id, queue_id: queueId, at: Date.now() });
  }
  // A sender that moved its cursor ahead optimistically names rollbackTo: a
  // post the server refused or never got puts it back, unless a later job has
  // moved it on since. An unknown outcome keeps it, since the post may have
  // been kept, and so does a refusal for want of a run, which a resend repeats,
  // and a post kept to go again as it was sent.
  const dropped = sent.some((r) => r.status === "fulfilled" && r.value.refused);
  const rollback = !dropped && outcomes.some((o, i) => !held[i] && (o === "refused" || o === "unreached"));
  if (!appends.length && job.cursorPath && Number.isInteger(job.rollbackTo) && rollback) {
    if (cursor.read(job.cursorPath).trim() === String(job.advanceTo)) cursor.write(job.cursorPath, job.rollbackTo);
  }
  // The cursor is settled: the next hand-off may read it.
  if (isPathId(job.lease)) release(job.lease.path, job.lease.id);

  let appendsOk = false;
  if (appends.length) {
    const { replies, refused } = await appendCited(appends, post, job.derivation, appendsStartBy);
    appendsOk = replies.length === appends.length;
    noteRecording(appends, replies);
    // The cursor moves only when every turn landed or was refused for good, or
    // past turns refused for want of a run, which a resend repeats; otherwise
    // the next Stop re-reads and retries (msg_id makes a resend idempotent).
    if ((appendsOk || refused) && job.cursorPath && Number.isInteger(job.advanceTo)) {
      cursor.write(job.cursorPath, job.advanceTo);
    }
  }
  return { postsOk, appendsOk, outcomes, results };
}

/** At most this many held writes go again in one flusher run. */
export const RESEND_MAX = 8;

/**
 * Send the held writes due for `serverUrl` and `token` again, each with the body
 * and headers it was held with, through `post(op, body, headers)` (a WireResult),
 * at most RESEND_MAX of them, and no post started after `startBy` (epoch ms). One
 * session's writes of one op go one at a time, oldest first, and stop at the
 * first that stays held or is not due by `now`, so none lands before an earlier
 * one or before its own wait; the queues go side by side (dueHeld). Each is
 * claimed first (claimHeld), so two flushers never send one twice, and goes
 * through the derivation of the job that held it (sendCited), as its first
 * send did: a cited run the server has no record of, a `labels: []` the bot
 * rules refuse and a `proposed` capture its reads attribute each go once more
 * as that send's fallback sends them. A fallback is one more post and also
 * starts only by `startBy`: past it, it is not sent (TOO_LATE), and the write,
 * which the refusal before it left unstored, is kept as the fallback would have
 * carried it. Any other write kept is kept as the last request carried it. By
 * the answer:
 *   ok                 dropped: it landed
 *   held again, or refused for now (refusedForNow: 429, `retryable: true`)
 *                      kept, its wait doubled, and never shorter than the
 *                      answer's `retry_after_s` (heldWaitMs)
 *   unreached          kept, its wait as it was (the gate or the network held
 *                      it, or `startBy` passed before its post)
 *   refused, unknown   dropped: a refusal a resend repeats, or a write that may
 *                      have been kept, which is never sent twice
 * One held more than seven days ago, or whose session now reads off the record or
 * flagged by the session rule, is dropped unsent (heldMayGo). Resolves to the
 * count of each: {sent, held, dropped}.
 */
export async function resendHeld(
  post,
  { serverUrl, token, now = Date.now(), env = process.env, mayGo = heldMayGo, startBy = Infinity } = {},
) {
  const counts = { sent: 0, held: 0, dropped: 0 };
  let left = RESEND_MAX;
  const sendOne = async ({ op, body, headers, derivation }) => {
    const { sid, noRun } = citingOf(derivation);
    const bounded = (o, b) => (Date.now() < startBy ? post(o, b, headers ?? undefined) : TOO_LATE);
    try {
      return await sendCited(bounded, op, body, sid, noRun);
    } catch {
      return { res: CLIENT_ERROR, sent: body };
    }
  };
  await Promise.all(
    dueHeld({ serverUrl, token, now, env }).map(async (queue) => {
      for (const { file, entry } of queue) {
        // A later write of the queue can wait longer than its head: it waits for a later run.
        if (left <= 0 || Date.now() >= startBy || entry.next_ms > now) return;
        const claim = claimHeld(file);
        // Another flusher took it, and sends the rest of its queue after it.
        if (!claim) return;
        if (!mayGo(entry, { now, env })) {
          counts.dropped += 1;
          settleHeld(file, claim, null);
          continue;
        }
        left -= 1;
        const { res, sent } = await sendOne(entry);
        const outcome = outcomeOf(res);
        const later = heldFor(res) || (outcome === "refused" && refusedForNow(res));
        if (!later && outcome !== "unreached") {
          counts[outcome === "ok" ? "sent" : "dropped"] += 1;
          settleHeld(file, claim, null);
          continue;
        }
        // Kept as the last request carried it, and the rest of its queue waits behind it.
        counts.held += 1;
        const attempts = later ? entry.attempts + 1 : entry.attempts;
        settleHeld(file, claim, { ...entry, body: sent, attempts, next_ms: Date.now() + heldWaitMs(attempts, res) });
        return;
      }
    }),
  );
  return counts;
}

/** A save's JobReport: its id and the identity of the window body `body`
 *  it posts, user_id only when the body has one. */
export function reportFor(id, body) {
  return {
    id,
    org: body.org,
    namespace: body.namespace,
    agent: body.agent,
    ...("user_id" in body && { user_id: body.user_id }),
    session_id: body.session_id,
  };
}

const NOT_EXTRACTED = new Set(["pending", "running", "held"]);

/** Whether save `job`'s session has a deferred window from the last
 *  ORDER_WINDOW_MS not extracted yet, by one status call of the queue ids its
 *  notices file holds; false for a job that is no save, and when the call
 *  failed. */
async function savePending(job, post) {
  if (!isPathId(job.notice) || typeof job.report?.id !== "string") return false;
  const ids = queuedSince(readNoticeFile(job.notice.path), Date.now() - ORDER_WINDOW_MS);
  return ids.length > 0 && Boolean((await queueStatus(post, job.report, ids, job.posts[0]?.headers))?.pending);
}

/** One memory.extraction_status_mine of `queueIds`: whether any is not
 *  extracted yet (a held batch included), the done and failed ids, and the
 *  ids it lists as unknown (no batch this token may read), or null when the
 *  call failed. */
export async function queueStatus(post, report, queueIds, headers) {
  const body = { org: report.org, namespace: report.namespace, queue_ids: queueIds.slice(0, QUEUE_IDS_MAX) };
  const out = bodyOf(await post("memory.extraction_status_mine", body, headers, REPORT_REQUEST_MS).catch(() => null));
  if (!Array.isArray(out?.batches)) return null;
  const ids = (status) => out.batches.filter((b) => b?.status === status).map((b) => b.queue_id);
  return {
    pending: out.batches.some((b) => NOT_EXTRACTED.has(b?.status)),
    done: ids("done"),
    failed: ids("failed"),
    unknown: Array.isArray(out.unknown) ? out.unknown : [],
  };
}

// The user_id the server reads for a body that sends none.
const NO_USER = "-";

/** Lists the rows a save inserted, the only rows its `save:<id>` tag is on,
 *  under the window's identity and, in parallel, under each other namespace and
 *  user_id the write's `answer` names in `withheld.kept_in` (keptHomes).
 *  Returns keptOf's fields with the answer's kept keys (asideKeys) counted, or
 *  null when any list fails. The window's list never reads "*": extracted rows
 *  carry the capture's session id, and a user_id the window did not send reads
 *  as the same default on both. The server stores a kept row under its
 *  person's user_id, and only a list sent with that user_id returns it. Held
 *  rows are included, or the review line would never show. */
export async function listSaved(post, report, headers, answer = null) {
  const body = {
    org: report.org,
    namespace: report.namespace,
    agent: report.agent,
    ...("user_id" in report && { user_id: report.user_id }),
    session_id: report.session_id,
    tags: [`save:${report.id}`],
    include_proposed: true,
    limit: 50,
    preview_chars: 120,
  };
  const user = report.user_id ?? NO_USER;
  const homes = keptHomes(answer).filter((h) => h.namespace !== report.namespace || h.user_id !== user);
  const outs = await Promise.all(
    [body, ...homes.map((home) => ({ ...body, ...home }))].map(async (b) =>
      bodyOf(await post("memory.list", b, headers, REPORT_REQUEST_MS).catch(() => null)),
    ),
  );
  if (!outs.every((out) => Array.isArray(out?.entries))) return null;
  return keptOf(
    outs.flatMap((out) => out.entries),
    asideKeys(answer),
  );
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Call `poll` every `everyMs` while a call can start by `deadline`; its
 *  first answer other than undefined. */
async function pollUntil(everyMs, deadline, { now, sleep }, poll) {
  while (now() + everyMs <= deadline) {
    await sleep(everyMs);
    const answer = await poll();
    if (answer !== undefined) return answer;
  }
  return undefined;
}

/**
 * After the post of a save (`result`), learn what it kept and write its
 * outcome to the job's notices file:
 *   failed   the server refused the post or was never reached; `denied` for a 401 or a 403
 *            other than `review_required`, which refuses the capture, not the token
 *   done     what the save's rows are: listed at once after an inline reply, or once a
 *            deferred batch is done (asked every STATUS_POLL_MS); after a post whose
 *            outcome is unknown, at the first list (every LIST_POLL_MS) that finds any,
 *            since the inline write lands as one bulk write
 *   unknown  none of that by `deadline`, a list that failed, or a failed batch, whose
 *            turns are in the queue, not after the cursor; a queue id the server lists
 *            as unknown ends the polling at once, since asking again changes nothing;
 *            and a done batch whose list finds nothing while the lists read no per-item
 *            row (`perItem` false): no write's answer names the rows that batch kept in
 *            the person's own memories alone, which such a list leaves out
 */
export async function runReport(
  job,
  result,
  { post, now = Date.now, sleep = delay, deadline, perItem = automaticPerItemSetting(process.env, loomConfig()).value },
) {
  const { report, notice } = job ?? {};
  if (!isPathId(notice) || typeof report?.id !== "string") return;
  const headers = job.posts?.[0]?.headers;
  const write = ({ e, ...rest }) => appendNotice(notice.path, { e, id: report.id, ...rest, at: now() });
  const clock = { now, sleep };
  const o = outcomeOf(result);
  if (o === "refused" || o === "unreached") {
    const status = result.status;
    const review = result.body?.detail?.reason === "review_required";
    const denied = o === "refused" && (status === 401 || (status === 403 && !review));
    return write({ e: "failed", reason: reasonOf(result), ...(denied && { denied: true }) });
  }
  let listed = null;
  if (o === "unknown") {
    listed = await pollUntil(LIST_POLL_MS, deadline, clock, async () => {
      const found = await listSaved(post, report, headers);
      return found && found.n + found.proposed > 0 ? found : undefined;
    });
  } else if (result.body.deferred === true || result.body.queue_id) {
    const queueId = String(result.body.queue_id || "");
    // The last status poll ends by the deadline, so a done batch's list still ends before the exit.
    const status =
      queueId &&
      (await pollUntil(STATUS_POLL_MS, deadline - REPORT_REQUEST_MS, clock, async () => {
        const s = await queueStatus(post, report, [queueId], headers);
        return s?.done.length ? "done" : s?.failed.length || s?.unknown.length ? "failed" : undefined;
      }));
    if (status === "done") listed = await listSaved(post, report, headers);
    if (perItem === false && listed && !listed.n && !listed.proposed) listed = null;
  } else {
    // Rows kept in the person's own memories alone are named by the write's answer,
    // which says where: the lists read per-item rows as the setting says, so they
    // may leave them out.
    listed = await listSaved(post, report, headers, result.body);
  }
  write(listed ? { e: "done", ...listed } : { e: "unknown" });
}
