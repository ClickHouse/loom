// Writes the server held because what labels them could not be read: a 503
// whose reason is `derivation_pending` (the record of the run's reads, or the
// label state of what the write read) or `run_label_unavailable` stored
// nothing, and the same request passes once that record reads again. A hook
// write answered so, and not marked `retryable: false`, is kept whole in a
// durable file of its own (lib/durable-state.mjs, kind `held`): a capture, a
// brief or a session memory window, whose op is not idempotent, but the server
// gives those answers before it stores anything. (A write held for good by
// reads its run lost is marked `retryable: false`: a window so answered is read
// again from the transcript instead.) It is kept with the body and headers it
// was last sent with and the citation of the job that sent it (`derivation`),
// and the flusher (hooks/loom-flush.mjs) that a later hook starts sends it
// again through that citation (resendHeld in lib/flush-job.mjs, sendCited),
// with the fallbacks of its first send: never rebuilt from the transcript,
// which would send turns the held write did not hold.
//
// One session's held writes of one op form a queue: they go again one at a
// time, oldest first, so a brief is revised with its windows in the order
// they were made, and a flusher post of an op its session holds an earlier
// write of is held behind it, unsent (heldAhead). A queue waits while its
// oldest write is not due or another flusher is sending one of its writes (a
// claim), and a resend stops at the first of its writes not due.
//
// A held write goes again only to the server and token it was sent with (the
// token kept as a fingerprint, never itself), only while its session reads on
// the record and unflagged by the session rule of the client that held it,
// and is dropped seven days after it was held, as the code hook's event files
// are. It waits 30 s, doubling to an hour, and never less than the
// `retry_after_s` the server's answer names: a write held until its writer's
// own reads leave the token's window names that wait, which can be hours.
//
// Imports only node: modules and the state modules the send gate reads.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { HELD_KEEP_MS, durablePath, readDurable, writeDurable } from "./durable-state.mjs";
import { hookClient } from "./hook-client.mjs";
import { sessionView } from "./session-lineage.mjs";
import { sessionProtection } from "./session-protection.mjs";
import { removeFile, touchPrivateFile } from "./tmp-state.mjs";

/** The 503 reasons whose write passes, unchanged, once the record reads again. */
export const HELD_REASONS = new Set(["derivation_pending", "run_label_unavailable"]);
/** At most this many held writes; past it a new one is not kept. */
export const HELD_MAX = 100;
const FIRST_WAIT_MS = 30 * 1000;
const LONGEST_WAIT_MS = 60 * 60 * 1000;

/** Whether `res` (a WireResult) holds its write for an unreadable record: 503 with
 *  one of HELD_REASONS, and not marked `retryable: false` (a run that lost reads,
 *  which no resend passes). */
export function heldFor(res) {
  const detail = res?.body?.detail;
  return Number(res?.status) === 503 && HELD_REASONS.has(detail?.reason) && detail?.retryable !== false;
}

/** Whether `res` (a WireResult) refused a write for now: 429, or an answer the
 *  server marks `retryable: true`, which the same request passes later. */
export function refusedForNow(res) {
  return Number(res?.status) === 429 || res?.body?.detail?.retryable === true;
}

/** How long a held write waits after `attempts` resends the server held again:
 *  30 s doubling, at most an hour, and never less than the `retry_after_s` of
 *  the answer `res` that held it, at most HELD_KEEP_MS. */
export function heldWaitMs(attempts, res = null) {
  const backoff = Math.min(2 ** Math.max(0, attempts) * FIRST_WAIT_MS, LONGEST_WAIT_MS);
  const hint = Number(res?.body?.detail?.retry_after_s) * 1000;
  return Number.isFinite(hint) && hint > backoff ? Math.min(hint, HELD_KEEP_MS) : backoff;
}

const fingerprint = (token) => crypto.createHash("sha256").update(String(token)).digest("hex").slice(0, 16);

/** The held writes' directory under `env`'s durable root. */
function heldDir(env) {
  return path.dirname(durablePath("held", "-", { env }));
}

/** The names in the held writes' directory: the writes (`.json`), and the claims
 *  and the writes being written beside them (`.tmp`). */
function heldNames(env) {
  try {
    return fs.readdirSync(heldDir(env));
  } catch {
    return [];
  }
}

const isEntry = (v) =>
  v?.v === 1 &&
  typeof v.op === "string" &&
  v.body !== null &&
  typeof v.body === "object" &&
  typeof v.server === "string" &&
  typeof v.token === "string" &&
  typeof v.session === "string" &&
  Number.isSafeInteger(v.attempts) &&
  Number.isFinite(v.held_ms) &&
  Number.isFinite(v.next_ms);

/** The held writes for `serverUrl` and `token`, oldest first, as {file, entry,
 *  taken}: `taken` for a claim another flusher is sending or a write not yet in
 *  place. One that cannot be read, or that names another server or token, is
 *  left out. */
function listHeld(serverUrl, token, env) {
  const fp = fingerprint(token);
  const out = [];
  for (const name of heldNames(env)) {
    const file = path.join(heldDir(env), name);
    const got = readDurable(file);
    const entry = got.state === "ok" ? got.value : null;
    if (isEntry(entry) && entry.server === String(serverUrl) && entry.token === fp) {
      out.push({ file, entry, taken: !name.endsWith(".json") });
    }
  }
  return out.sort((a, b) => a.entry.held_ms - b.entry.held_ms);
}

const queueKey = ({ session, op }) => `${session}\n${op}`;

/** Keep the write `body` of `op` for a resend to `serverUrl` with `token`, with
 *  the `headers` it was sent with and the `derivation` of its job (its session,
 *  and why it cites no run), for `client` (the host whose session rule judges
 *  it), after the wait the answer `res` that held it names (heldWaitMs). A write
 *  held behind an earlier one of its queue, never sent, has no `res`: it goes in
 *  its turn. False when it was not kept: HELD_MAX writes are held already, or
 *  the file could not be written. */
export function holdWrite(
  op,
  body,
  {
    derivation = null,
    headers = null,
    res = null,
    client = hookClient(),
    serverUrl,
    token,
    now = Date.now(),
    env = process.env,
  } = {},
) {
  if (!op || !body || typeof body !== "object" || !serverUrl || !token) return false;
  if (heldNames(env).filter((name) => name.endsWith(".json")).length >= HELD_MAX) return false;
  const key = `${now}:${process.pid}:${crypto.randomBytes(6).toString("hex")}`;
  return writeDurable(durablePath("held", key, { env }), {
    v: 1,
    op,
    body,
    ...(headers && typeof headers === "object" && { headers }),
    ...(derivation && typeof derivation === "object" && { derivation }),
    session: String(derivation?.session_id ?? ""),
    client: String(client),
    server: String(serverUrl),
    token: fingerprint(token),
    attempts: 0,
    held_ms: now,
    next_ms: now + (res ? heldWaitMs(0, res) : 0),
  });
}

/** Whether a write of `op` for `session` is held for `serverUrl` and `token`, in
 *  place, claimed or being written: a later one sent now would land first. */
export function heldAhead(op, session, { serverUrl, token, env = process.env } = {}) {
  if (!session || !serverUrl || !token) return false;
  const key = queueKey({ session, op });
  return listHeld(serverUrl, token, env).some(({ entry }) => queueKey(entry) === key);
}

/** The queues of held writes due by `now` for `serverUrl` and `token`: one
 *  session's writes of one op, oldest first, as {file, entry}, whose oldest is
 *  due and none of which another flusher took. */
export function dueHeld({ serverUrl, token, now = Date.now(), env = process.env } = {}) {
  if (!serverUrl || !token) return [];
  const queues = new Map();
  for (const held of listHeld(serverUrl, token, env)) {
    const key = queueKey(held.entry);
    if (!queues.has(key)) queues.set(key, []);
    queues.get(key).push(held);
  }
  return [...queues.values()]
    .filter((queue) => queue[0].entry.next_ms <= now && !queue.some(({ taken }) => taken))
    .map((queue) => queue.map(({ file, entry }) => ({ file, entry })));
}

/** Take the held write `file` for one resend: renamed to a claim no other process
 *  lists as due, and touched, since a rename keeps the time of a file last
 *  written up to an hour ago: the durable sweep removes the claim an hour after
 *  it was taken if this process dies before it settles it. The claim's path, or
 *  "" when another process took it first. */
export function claimHeld(file) {
  const claim = `${file}.${process.pid}.${crypto.randomBytes(3).toString("hex")}.tmp`;
  try {
    fs.renameSync(file, claim);
  } catch {
    return "";
  }
  touchPrivateFile(claim);
  return claim;
}

/** Settle the claim of held write `file`: `entry` written back for a later
 *  resend, or, with null, the write dropped. A write-back that fails puts the
 *  claim back as it was. */
export function settleHeld(file, claim, entry) {
  if (entry && !writeDurable(file, entry)) {
    try {
      fs.renameSync(claim, file);
      return;
    } catch {
      /* dropped with its claim */
    }
  }
  removeFile(claim);
}

/** Whether held write `entry` may still go at `now`: held less than seven days
 *  ago, by a session that reads on the record now and that the session rule of
 *  the client that held it does not flag (a write that names no session has
 *  none to read). */
export function heldMayGo(entry, { now = Date.now(), env = process.env } = {}) {
  if (now - entry.held_ms > HELD_KEEP_MS) return false;
  if (!entry.session) return true;
  if (sessionView(entry.session, { env }).off) return false;
  return !sessionProtection(entry.client || hookClient(), entry.session, { env }).protected;
}
