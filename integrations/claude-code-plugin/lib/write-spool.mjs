// The write spool: a fire-and-forget write with no answer that settles it (a
// refused connection, no answer inside the request bound, a 5xx to send again,
// a 2xx that is not Loom's answer: `spoolable`, `writeOutcome`) waits here in
// $TMPDIR and is posted again later, with the Idempotency-Key it was first
// sent with, so a write the server committed whose answer was lost is not
// stored twice. Only the ops in SPOOLED_OPS opt in.
//
// Files, owner-only through lib/tmp-state.mjs and named by hashes of
// `<server>|<token jti>` (a spool holds one server's and one token's writes,
// as lib/code-events.mjs keeps its events):
//   loom-write-spool-<h>.writes.jsonl         the spool, one JSON line a write
//   loom-write-spool-claim-<h>.writes.jsonl   lines a replayer or a trim took
//   loom-write-spool-<h>.drops.json           what was dropped: {reason: {n, ts}}
// The two extensions keep them out of the day-old sweep of lib/tmp-state.mjs
// (STATE_FILE_RE takes one): this module expires lines itself, by their
// ts_ms, after MAX_AGE_MS.
//
// A line holds the request's body and its non-secret headers, never the
// bearer. A token with no `jti` has no spool: its write is lost, as it was.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { writeDurable } from "./durable-state.mjs";
import { outcomeOf, spawnDetached } from "./flush-job.mjs";
import { hookClient } from "./hook-client.mjs";
import { requestJson, requestTimeoutMs, resolveServerUrl, resolveToken, tokenId } from "./loom-client.mjs";
import { sendCited } from "./run-citation.mjs";
import { sessionView } from "./session-lineage.mjs";
import { PROTECTION_ENV, SHELL_ROOT_ENV, sessionProtection } from "./session-protection.mjs";
import {
  claimFile,
  fileLines,
  ownFiles,
  ownFilesAnyLinks,
  readJsonFile,
  readPrivateFile,
  removeFile,
  tmpStatePath,
  writeJsonFile,
  writePrivateFile,
} from "./tmp-state.mjs";

export const SPOOLED_OPS = new Set(["observe.record", "cost.record_turns"]);
export const MAX_EVENTS = 2000;
export const MAX_BYTES = 8 * 1024 * 1024;
export const MAX_AGE_MS = 24 * 60 * 60 * 1000;
// A claim this old lost its process: the next replay takes it over.
const CLAIM_STALE_MS = 10 * 60 * 1000;
export const REPLAY_DEADLINE_MS = 60 * 1000;
// A replayer starts at most this often for one server and token.
const REPLAY_EVERY_MS = 60 * 1000;
// The least bound of a replayed post, as dispatchFlush gives a flusher: no hook waits for it, and
// under the hook's own few seconds a slow server would never take a write.
const REPLAY_POST_MS = 15 * 1000;
const REPLAYER = fileURLToPath(new URL("../hooks/loom-write-replay.mjs", import.meta.url));

const LINES_EXT = ".writes.jsonl";
const SPOOL_RE = /^loom-write-spool-[0-9a-f]{12}\.writes\.jsonl$/;
const CLAIM_RE = /^loom-write-spool-claim-[0-9a-f]{12}\.writes\.jsonl$/;
const DROPS_RE = /^loom-write-spool-[0-9a-f]{12}\.drops\.json$/;
// The temporary file addDrops renames, or mergeBack links, into place, left by a process that stopped before.
const SPOOL_TMP_RE = /^loom-write-spool-[0-9a-f]{12}\.(?:drops\.json|writes\.jsonl)\.\d+\.[0-9a-f]{6}\.tmp$/;
const TMP_STALE_MS = 60 * 1000;
const DROP_KEYS = ["evicted", "expired", "refused", "conflict", "off_record"];
// Headers a line never keeps: nothing in it may let another process act as the token.
const SECRET_HEADERS = new Set(["authorization", "proxy-authorization", "cookie", "set-cookie"]);

// A request that failed without an answer for a reason a later try may fix. An
// explicit list, not UNREACHED_CODES (lib/flush-job.mjs): that one holds the
// codes of a send the off-record gate held, no token and a malformed request,
// which must never reach a disk.
const NETWORK_CODES = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "ENETUNREACH",
  "EHOSTUNREACH",
  "ENETDOWN",
  "EHOSTDOWN",
  "ECONNRESET",
  "EPIPE",
  "ETIMEDOUT",
  "TIMEOUT",
]);
// A spool past a cap is trimmed to this share of both, so one rewrite serves many appends.
const TRIM_TO = 0.9;
// The server keeps the answer of a key for 24 h from the first request that claimed
// or stored it, which follows the send. A line at most this old when a pass starts is
// posted within one deadline of that, which leaves another for the server: it can
// look the key up well after the request was sent.
const REPLAY_MAX_AGE_MS = MAX_AGE_MS - 2 * REPLAY_DEADLINE_MS;

/** Whether the process that took the claim with the stat `st` is gone, by ctime, the time
 *  of its rename. A ctime that far in the future was set before the clock went back: its
 *  age is unknown, and a claim nobody takes over loses its lines. */
const claimStale = (st, now) => Math.abs(now - st.ctimeMs) >= CLAIM_STALE_MS;

/** Whether a write whose answer was `res` ({status, body, error, code}, as
 *  lib/loom-client.mjs requestJson gives it) waits in the spool: no answer for
 *  a network reason (an empty code with an error is a socket that hung up), a
 *  502, 503 or 504 with no Loom error body (a proxy in front of a stopped
 *  server), or a 5xx the server marks retryable (a store not up yet). Never a
 *  send the off-record gate held, no token, a malformed request or a TLS
 *  failure. */
export function spoolable(res) {
  const status = Number(res?.status) || 0;
  if (status === 0) {
    const code = String(res?.code ?? "");
    return code ? NETWORK_CODES.has(code) : Boolean(res?.error);
  }
  if (status >= 500 && res?.body?.detail?.retryable === true) return true;
  return (status === 502 || status === 503 || status === 504) && outcomeOf(res) === "unknown";
}

const spoolPath = (srv, tid, tmp) => tmpStatePath("write-spool", `${srv}|${tid}`, { ext: LINES_EXT, tmp });
const dropsPath = (srv, tid, tmp) => tmpStatePath("write-spool", `${srv}|${tid}`, { ext: ".drops.json", tmp });
const claimOf = (file, tmp) => claimFile(file, { kind: "write-spool-claim", ext: LINES_EXT, tmp });

/** A spool line as {raw, line, ts, bytes}, null when it is not one. */
function parsed(raw) {
  try {
    const line = JSON.parse(raw);
    const ok =
      line?.v === 1 &&
      Number.isFinite(line.ts_ms) &&
      ["srv", "tid", "op", "key"].every((k) => typeof line[k] === "string" && line[k]);
    return ok ? { raw, line, ts: line.ts_ms, bytes: Buffer.byteLength(raw) + 1 } : null;
  } catch {
    return null;
  }
}

/** Run `use()` and give its result. When it refuses `file` for a second link
 *  (ELINKED), remove our own temporary names of the same inode and run it once
 *  more. Such a name is left by a write-back (mergeBack) that stopped, or could
 *  not remove it, after linking it into place, and every read and append refuses
 *  the file while it stays. Removing it is safe at any age: it is the removal
 *  that write-back still owes. */
function unlinked(file, use) {
  try {
    return use();
  } catch (e) {
    if (e?.code !== "ELINKED") throw e;
    // None when a claim renamed it away since the refusal: use() meets the path afresh.
    const at = fs.lstatSync(file, { throwIfNoEntry: false });
    if (at) {
      for (const t of ownFilesAnyLinks(path.dirname(file), SPOOL_TMP_RE)) {
        if (t.st.dev === at.dev && t.st.ino === at.ino) removeFile(t.file);
      }
    }
    return use();
  }
}

/** The lines of claim `file`: [] when it is gone, null when it cannot be read
 *  (an I/O error, not ours): the caller leaves the claim for a later pass, as an
 *  empty read would lose its lines. */
function claimLines(file) {
  try {
    return unlinked(file, () => readPrivateFile(file))
      .split("\n")
      .filter(Boolean);
  } catch (e) {
    return e?.code === "ENOENT" ? [] : null;
  }
}

/** The {n, ts} of one reason in a drops file; zeros for a missing or malformed one. */
const dropOf = (v) => ({ n: Number(v?.n) || 0, ts: Number(v?.ts) || 0 });

/** Add `counts` ({reason: n}) to the drop counts of one server and token, each
 *  reason with the time of its last drop. A reason's count older than
 *  MAX_AGE_MS is forgotten, so a doctor warning ends a day after its last drop,
 *  whatever else was dropped since; a reason not in `counts` is left as it was.
 *  With nothing to add the file is not touched, so no other hook's count is lost. */
function addDrops(srv, tid, counts, { tmp, now }) {
  if (!DROP_KEYS.some((k) => counts[k])) return;
  const file = dropsPath(srv, tid, tmp);
  const old = readJsonFile(file, {});
  const next = {};
  for (const k of DROP_KEYS) {
    const was = dropOf(old[k]);
    if (counts[k]) next[k] = { n: (was.ts > now - MAX_AGE_MS ? was.n : 0) + counts[k], ts: now };
    else if (was.n) next[k] = was;
  }
  // The rename keeps a reader from seeing a half-written file; two counters at
  // the same instant can still lose one update (the counts only feed the doctor).
  writeDurable(file, next);
}

/** Append the one-line `raw` to the spool at `file`, again when a claim (a replay's or a
 *  trim's rename) moved the file between the open and the write: the claimer
 *  may have read it before the line landed. A line it did read is posted twice
 *  under one Idempotency-Key, which the server stores once. Every append starts
 *  with a newline, so a fragment another writer leaves at any moment stays a
 *  line of its own, which no reader parses; readers skip the empty lines. An
 *  append cut short goes again whole, since another writer's may follow the
 *  part. Throws when no try kept the line for certain, and appendWrite counts
 *  the write as dropped. */
function appendLine(file, raw) {
  for (let tries = 0; tries < 4; tries += 1) {
    try {
      unlinked(file, () => writePrivateFile(file, `\n${raw}\n`, { append: true, whole: true }));
      return;
    } catch (e) {
      if (e?.code !== "EMOVED" && e?.code !== "ESHORT") throw e;
    }
  }
  throw Object.assign(new Error(`${file} was moved or cut short again and again while appended`), { code: "EMOVED" });
}

/** One write's identity: one Idempotency-Key of one server and token. */
const idOf = ({ line }) => `${line.srv}|${line.tid}|${line.key}`;

/** `list` without a second copy of a write, the first kept: a failed put-back
 *  can leave a line both in the spool and in the claim it came from. */
function distinct(list) {
  const seen = new Set();
  return list.filter((l) => !seen.has(idOf(l)) && seen.add(idOf(l)));
}

/** Of `lines` (parsed), drop a second copy and what is expired; then, only when what is left is past
 *  MAX_EVENTS or MAX_BYTES, its oldest lines down to TRIM_TO of both: {keep, expired,
 *  evicted}, `keep` oldest first. The newest line stays when it fits MAX_BYTES alone. */
function settle(lines, now) {
  let expired = 0;
  const keep = distinct([...lines].sort((a, b) => a.ts - b.ts)).filter((l) => {
    if (now - l.ts > MAX_AGE_MS) expired += 1;
    return now - l.ts <= MAX_AGE_MS;
  });
  let bytes = keep.reduce((n, l) => n + l.bytes, 0);
  let evicted = 0;
  if (keep.length > MAX_EVENTS || bytes > MAX_BYTES) {
    while (keep.length > MAX_EVENTS * TRIM_TO || bytes > MAX_BYTES * (keep.length > 1 ? TRIM_TO : 1)) {
      bytes -= keep.shift().bytes;
      evicted += 1;
    }
  }
  return { keep, expired, evicted };
}

/** The number of lines in `file`, empty ones aside, and the oldest ts_ms one starts with
 *  (Infinity for none), from one read and no JSON parse. Every line is looked
 *  at: a failed send is appended when it fails, with the time it was sent, so a
 *  later line can be the older one. */
function scanLines(file) {
  const text = readPrivateFile(file);
  let count = 0;
  for (let at = text.indexOf("\n"); at !== -1; at = text.indexOf("\n", at + 1)) {
    if (at > 0 && text[at - 1] !== "\n") count += 1;
  }
  let oldest = Infinity;
  for (const [, ts] of text.matchAll(/^\{"v":1,"ts_ms":(\d+),/gm)) oldest = Math.min(oldest, Number(ts));
  return { count, oldest };
}

/** Whether a line of `file` is older than MAX_AGE_MS; false when it cannot be
 *  read. */
function holdsOldLine(file, now) {
  try {
    return now - scanLines(file).oldest > MAX_AGE_MS;
  } catch {
    return false;
  }
}

/** Enforce the caps on the spool of one server and token. A spool within
 *  them costs a stat and a read of the file (scanLines, at most MAX_BYTES),
 *  with no JSON parse. Only a file past MAX_EVENTS lines or MAX_BYTES, or
 *  holding a line a day old, is parsed: it is claimed by rename and what
 *  settle keeps is put back, so a line another process appends meanwhile lands
 *  in a new file, kept. The file also counts fragments, expired lines and second
 *  copies, so its size only says when to parse, never what to evict; put back,
 *  it is within the caps and holds none of them. */
function trim(srv, tid, { tmp, now }) {
  const file = spoolPath(srv, tid, tmp);
  try {
    const { size } = fs.statSync(file);
    const { count, oldest } = scanLines(file);
    if (size <= MAX_BYTES && count <= MAX_EVENTS && now - oldest <= MAX_AGE_MS) return;
  } catch {
    return; // claimed since the append, even between the stat and a read: its claimer settles the lines
  }
  const taken = claimOf(file, tmp);
  if (!taken) return;
  const read = claimLines(taken);
  if (!read) return; // the claim stays whole: a later replay or sweep takes it over
  const dropped = mergeBack(file, read.map(parsed).filter(Boolean), { tmp, now });
  removeFile(taken);
  addDrops(srv, tid, dropped, { tmp, now });
}

/** Write `lines` (parsed, taken from a spool or a claim, so possibly older
 *  than what was appended since) back into the spool at `file`, oldest first,
 *  as one temporary file linked into place: a reader never sees half of it, and
 *  a failure leaves the spool as it was. What was appended meanwhile is claimed
 *  and merged in, and settle runs on the whole, every time from the full set, so
 *  the file is within the caps whatever was appended. Returns the {expired,
 *  evicted} of the merge that was linked, for the caller to count.
 *  A writer whose append lands in a claim, or in a file claimed since, is
 *  appended again by appendLine (writePrivateFile's `whole`); one that creates a
 *  fresh spool before the link makes the link fail (EEXIST), and that spool is
 *  claimed and merged too, a few times over. Throws, leaving every claim it
 *  took for a later replay to take over once stale, when it cannot read one or
 *  write the result; the caller keeps its own claims. */
function mergeBack(file, lines, { tmp, now }) {
  const claims = [];
  let all = lines;
  for (let tries = 0; tries < 4; tries += 1) {
    const taken = claimOf(file, tmp);
    if (taken) {
      claims.push(taken);
      const read = claimLines(taken);
      if (!read) throw new Error(`${taken} cannot be read`);
      all = [...all, ...read.map(parsed).filter(Boolean)];
    }
    const { keep, ...dropped } = settle(all, now);
    const part = `${file}.${process.pid}.${crypto.randomBytes(3).toString("hex")}.tmp`;
    let done = !keep.length; // nothing to link
    try {
      if (!done) {
        writePrivateFile(part, keep.map((l) => `${l.raw}\n`).join(""));
        fs.linkSync(part, file);
        done = true;
      }
    } catch (e) {
      if (e?.code !== "EEXIST") throw e;
    } finally {
      removeFile(part);
    }
    if (done) {
      for (const c of claims) removeFile(c);
      return dropped;
    }
  }
  throw new Error(`${file} was created again and again while written back`);
}

/** Write `lines` (parsed) back into the spools their identities name, in
 *  order, and count what that dropped once every one is back: when one throws,
 *  the caller's claims stay, and a later pass drops and counts their lines. */
function restore(lines, { tmp, now }) {
  const ids = new Map();
  for (const l of lines) {
    const id = `${l.line.srv}|${l.line.tid}`;
    ids.set(id, { srv: l.line.srv, tid: l.line.tid, lines: [...(ids.get(id)?.lines ?? []), l] });
  }
  const back = [...ids.values()].map(({ srv, tid, lines: group }) => ({
    srv,
    tid,
    dropped: mergeBack(spoolPath(srv, tid, tmp), group, { tmp, now }),
  }));
  for (const { srv, tid, dropped } of back) addDrops(srv, tid, dropped, { tmp, now });
}

/** Count a write the spool could not keep as an `evicted` drop; never throws. */
function countLost(srv, tid, { tmp, now }) {
  try {
    addDrops(srv, tid, { evicted: 1 }, { tmp, now });
  } catch {
    /* the count is only for the doctor */
  }
}

/**
 * Keep one write for a later replay: `line` is {srv, tid, op, key,
 * session_id, client, root, headers, body, ts_ms} (ts_ms, when the request was
 * sent, defaults to `now`), the request as it was sent, with the client and root
 * that find its session's flag (sessionOff). Only those fields are written, with
 * `authorization` and any cookie dropped from `headers`. Nothing is written for
 * a line with no `tid` (a token with no jti), one that holds `bearer`, the
 * token the request was sent with (given, never read or written here), one
 * whose server URL holds an `@`, as one with a user or password does, or one
 * over MAX_BYTES (counted as evicted). Returns whether the line was written;
 * never throws, and never reads the network or renews a token, so it may run
 * in a process's exit.
 */
export function appendWrite(line, { tmp = os.tmpdir(), now = Date.now(), bearer = "" } = {}) {
  try {
    if (!line?.tid || !line.srv || !line.op || !line.key) return false;
    const headers = Object.fromEntries(
      Object.entries(line.headers ?? {}).filter(
        ([k, v]) => typeof v === "string" && !SECRET_HEADERS.has(k.toLowerCase()),
      ),
    );
    const raw = JSON.stringify({
      v: 1,
      ts_ms: Number(line.ts_ms) || now,
      srv: line.srv,
      tid: line.tid,
      op: line.op,
      key: line.key,
      session_id: line.session_id ?? "",
      client: line.client ?? "",
      root: line.root ?? "",
      headers,
      body: line.body,
    });
    if (bearer && raw.includes(bearer)) return false;
    // Not by the URL parser: it ends the host at a `#` or `?` in a password and then reports no user or password.
    if (line.srv.includes("@")) return false;
    if (Buffer.byteLength(raw) + 2 > MAX_BYTES) {
      countLost(line.srv, line.tid, { tmp, now });
      return false;
    }
    const { srv, tid } = line;
    try {
      appendLine(spoolPath(srv, tid, tmp), raw);
    } catch {
      countLost(srv, tid, { tmp, now });
      return false;
    }
    try {
      trim(srv, tid, { tmp, now });
    } catch {
      /* the line is kept; a trim that failed leaves its claim for a later pass */
    }
    return true;
  } catch {
    return false; // an unwritable tmp or an unresolvable server: the write is lost, as before
  }
}

/** What waits and what was dropped, over this user's spool and claim files
 *  of every server and token: `events` and `bytes` of the lines not older
 *  than MAX_AGE_MS (a key kept twice counts once), `oldestMs` the ts_ms of the oldest (0 for none), `drops`
 *  the counts by reason, each forgotten MAX_AGE_MS after the last drop of that
 *  reason (sweepExpiredSpools removes the file once all are). It only reads, and the hooks do not
 *  call it: it is the read the tests check the spool through (`loom doctor`
 *  reads the files itself). A spool that still has a write-back's temporary name
 *  as a second link (a process stopped between the link and the removal) is not
 *  counted until the next append, replay or session start removes that name.
 *  Never throws. */
export function spoolBacklog({ tmp = os.tmpdir(), now = Date.now() } = {}) {
  const out = { events: 0, bytes: 0, oldestMs: 0, drops: Object.fromEntries(DROP_KEYS.map((k) => [k, 0])) };
  const seen = new Set();
  try {
    for (const { file } of ownFiles(tmp, SPOOL_RE, CLAIM_RE)) {
      for (const l of fileLines(file).map(parsed)) {
        if (!l || now - l.ts > MAX_AGE_MS) continue;
        out.oldestMs = out.oldestMs ? Math.min(out.oldestMs, l.ts) : l.ts;
        // A key appended twice (appendLine after a claim moved the file) is one write.
        if (seen.has(idOf(l))) continue;
        seen.add(idOf(l));
        out.events += 1;
        out.bytes += l.bytes;
      }
    }
    for (const { file } of ownFiles(tmp, DROPS_RE)) {
      const d = readJsonFile(file, {});
      for (const k of DROP_KEYS) {
        const e = dropOf(d[k]);
        if (e.ts > now - MAX_AGE_MS) out.drops[k] += e.n;
      }
    }
  } catch {
    /* a listing that fails reads as nothing waiting */
  }
  return out;
}

/** What the 2xx answer `res` to a write says of it: "sent"; "keep" when it lacks what
 *  Loom's answer always holds, an observation's `memory_key` or the `recorded` count of
 *  a usage write that sent turns (cut off, or a proxy's own answer: the server may not
 *  have the write); "unrecorded" when the usage insert failed (`recorded: 0`). */
export function writeOutcome(res, { op, body }) {
  if (op === "observe.record") return typeof res.body?.memory_key === "string" ? "sent" : "keep";
  if (!body?.turns?.length) return "sent";
  if (!Number.isInteger(res.body?.recorded)) return "keep";
  return res.body.recorded === 0 ? "unrecorded" : "sent";
}

/** What replaying a line did, from the answer to it: "sent", "conflict" and
 *  "refused" end it; "keep" leaves it, and every later line, for another pass.
 *  A server that says to retry (`detail.retryable`), is busy or down (503
 *  IDEMPOTENT_IN_PROGRESS, a 5xx that does not say it is final, a gateway's
 *  502, 503 or 504), answers a caller it will not serve yet (401, 429), or
 *  refuses for its own configuration (`detail.category`) is kept; so is a
 *  request that never got an answer. Every other answer, a 403
 *  or 404 included, would come again for these bytes: the line is dropped and
 *  the next one tried. A 2xx is judged by `writeOutcome`: "unrecorded" drops the line,
 *  since the server stores that answer under its key, and leaves every later one
 *  for another pass. */
function verdict(res, line) {
  const status = Number(res?.status) || 0;
  const detail = res?.body?.detail;
  if (status >= 200 && status < 300) return writeOutcome(res, line);
  if (status === 409 && detail?.code === "IDEMPOTENT_CONFLICT") return "conflict";
  // The server's own state (a store not set up, session protection off), not
  // this line's: every line would get the same answer, a later pass another.
  if (detail?.category === "configuration") return "keep";
  if (detail?.retryable === true || detail?.code === "IDEMPOTENT_IN_PROGRESS" || spoolable(res)) return "keep";
  if (status < 400 || status === 401 || status === 429) return "keep";
  if (status >= 500 && detail?.retryable !== false) return "keep";
  return "refused";
}

/** Whether a replay holds a line back: its session is off the record or flagged by
 *  the session rule, has a record that cannot be read, or an empty id (fail closed).
 *  The rule is read for the line's own client and root, not the replayer's. The "-"
 *  of a write whose host named no session has no record, so it is posted, as the
 *  live hook does. */
function sessionOff({ session_id: id, client, root }) {
  try {
    if (!id || sessionView(id).off) return true;
    return sessionProtection(client, id, { env: { [PROTECTION_ENV]: root } }).protected;
  } catch {
    return true;
  }
}

/** The default post: one request to the line's server, as the hook sent it. */
function postOp(srv) {
  return (op, body, { headers, token, timeoutMs }) =>
    requestJson(`${srv}/v1/${op}`, { body, token, timeoutMs, headers });
}

/**
 * Post the current server's and token's spooled writes again, oldest first,
 * each with the headers it was sent with and its own Idempotency-Key, until
 * `deadlineMs` (a duration, counted from the call, claiming and reading the
 * lines included, by the wall clock or the monotonic one, whichever ran further)
 * is used up. The spool is claimed by rename, so a
 * second replayer finds nothing; a claim left by a process that died is taken
 * over after CLAIM_STALE_MS. Per line: older than REPLAY_MAX_AGE_MS is
 * dropped (`expired`); an op that is not in SPOOLED_OPS is dropped
 * (`refused`); another server's or token's line is kept untouched; a line of a
 * session that is off the record (`isOff(line)`, by default the session
 * record, fail closed, read again before each post and before the put-back, so
 * for a line the pass did not reach too) is dropped (`off_record`); one whose op
 * `allowed(op)` refuses is kept; a 2xx ends it, except a usage write the server
 * did not record, which is dropped (`refused`) and stops the pass, and one that is
 * not Loom's answer (`writeOutcome`), which keeps it and stops the pass; a 409
 * IDEMPOTENT_CONFLICT drops it (`conflict`); an unreachable server, a 503
 * IDEMPOTENT_IN_PROGRESS, a retryable answer, a 5xx, a 401, a 429 or a
 * configuration refusal keeps it and stops the pass (`verdict`), unless its
 * session went off the record during the post: then it is dropped
 * (`off_record`) and the pass goes on; any other refusal, a 403 or 404 too, drops it (`refused`) and the pass goes on.
 * A line goes through sendCited, so one whose cited run the server does not
 * know is posted once more without the citation, under the same key.
 * Whatever is not done goes back to its spool in order, at the end of the pass
 * or when the process exits first. `post(op, body, {headers, token,
 * timeoutMs})` is requestJson's answer, replaceable for a test. Resolves to the
 * count of each outcome; never throws.
 */
export async function replayWrites({
  tmp = os.tmpdir(),
  now = Date.now(),
  post,
  deadlineMs = REPLAY_DEADLINE_MS,
  isOff = sessionOff,
  allowed = () => true,
} = {}) {
  const started = Date.now();
  const ticks = performance.now();
  const sum = { sent: 0, kept: 0, expired: 0, off_record: 0, conflict: 0, refused: 0 };
  const claims = [];
  const drops = new Map();
  const kept = [];
  let entries = [];
  let at = 0;
  let settled = false;
  let srv = "";
  let tid = "";
  const mine = ({ line }) => line.srv === srv && line.tid === tid;
  const tally = (l, reason) => {
    const id = `${l.line.srv}|${l.line.tid}`;
    const counts = drops.get(id) ?? { srv: l.line.srv, tid: l.line.tid };
    counts[reason] = (counts[reason] || 0) + 1;
    drops.set(id, counts);
    sum[reason] += 1;
  };
  // Put back what is not done, once: at the end of the pass, or, synchronously,
  // when the process exits first (the replayer's own exit timer included).
  const putBack = () => {
    if (settled) return;
    settled = true;
    try {
      const rest = [...kept, ...entries.slice(at)];
      const off = new Map(); // one read a session: up to 2,000 lines wait here
      const back = rest.filter((e) => {
        const id = JSON.stringify([e.line.session_id, e.line.client, e.line.root]);
        if (!mine(e)) return true;
        if (!off.has(id)) off.set(id, isOff(e.line) !== false);
        if (off.get(id)) tally(e, "off_record");
        return !off.get(id);
      });
      sum.kept = back.length;
      restore(back, { tmp, now });
      for (const { srv, tid, ...counts } of drops.values()) addDrops(srv, tid, counts, { tmp, now });
    } catch {
      return; // tmp not writable: the claims stay, and the next replay takes them over once stale
    }
    for (const c of claims) removeFile(c);
  };
  process.once("exit", putBack);
  try {
    srv = resolveServerUrl();
    const token = resolveToken();
    tid = tokenId(token);
    if (!tid) return sum;
    const send = post ?? postOp(srv);
    const own = claimOf(spoolPath(srv, tid, tmp), tmp);
    if (own) claims.push(own);
    for (const { file, st } of ownFiles(tmp, CLAIM_RE)) {
      if (claimStale(st, now) && !claims.includes(file)) {
        const taken = claimOf(file, tmp);
        if (taken) claims.push(taken);
      }
    }
    // A claim that cannot be read stays on disk, untouched, for a later pass.
    const read = [];
    for (const c of claims.splice(0)) {
      const got = claimLines(c);
      if (!got) continue;
      claims.push(c);
      read.push(...got);
    }
    // One post a key: a failed put-back can leave a line in a claim and in the spool.
    entries = distinct(
      read
        .map(parsed)
        .filter(Boolean)
        .sort((a, b) => a.ts - b.ts),
    );
    for (; at < entries.length; at += 1) {
      const e = entries[at];
      const { line } = e;
      if (now - e.ts > REPLAY_MAX_AGE_MS) {
        tally(e, "expired");
        continue;
      }
      // Only the ops that opt in are ever sent from a spool file.
      if (!SPOOLED_OPS.has(line.op)) {
        tally(e, "refused");
        continue;
      }
      // Another server's or token's line: not this pass's to send.
      if (!mine(e)) {
        kept.push(e);
        continue;
      }
      // Asked again before every post: a pass lasts up to a minute, and a session
      // switched off the record during an earlier post must stop the later lines.
      if (isOff(line) !== false) {
        tally(e, "off_record");
        continue;
      }
      // An op whose plane is off waits.
      if (!allowed(line.op)) {
        kept.push(e);
        continue;
      }
      // sendCited may post a line again: no post starts past the deadline or off the record.
      const bounded = async (op, body) => {
        const held = { status: 0, body: null, code: "TIMEOUT" };
        if (isOff(line) !== false) return held;
        const headers = { ...line.headers, "Idempotency-Key": line.key };
        const bound = requestTimeoutMs();
        // Last, so that the time the reads above took counts.
        // The wall clock can be set back during a pass; the monotonic one can stop in a sleep.
        // Whole, since AbortSignal.timeout throws on a fraction.
        const left = Math.floor(deadlineMs - Math.max(Date.now() - started, performance.now() - ticks));
        return left > 0 ? send(op, body, { headers, token, timeoutMs: Math.min(bound, left) }) : held;
      };
      let res;
      try {
        ({ res } = await sendCited(bounded, line.op, line.body, line.session_id, {}, { tmp }));
      } catch {
        break; // a post that throws did not deliver
      }
      const v = verdict(res, line);
      if (v === "keep") {
        if (isOff(line) === false) break;
        tally(e, "off_record"); // switched off during the post: the line leaves the disk now
        continue;
      }
      if (v === "unrecorded") {
        tally(e, "refused");
        at += 1; // the put-back starts after it
        break;
      }
      if (v === "sent") sum.sent += 1;
      else tally(e, v);
    }
  } catch {
    /* an unresolvable server or an unreadable tmp: what is not done goes back */
  } finally {
    process.removeListener("exit", putBack);
    putBack();
  }
  return sum;
}

/**
 * Start the detached replayer (hooks/loom-write-replay.mjs) when a spool of
 * this server and token waits and none started in the last REPLAY_EVERY_MS;
 * true when it started. Never awaited, never throws, and cheap when nothing
 * waits: one stat of the spool's path, or, without a `tid`, a directory listing
 * before the token is resolved, which can wait seconds for a renewal. With `orphans`, a claim older than
 * CLAIM_STALE_MS, whose replayer died, starts one too (a directory listing, so
 * only session start asks). Called after a 2xx answer that took a
 * spooled op's write (`srv` and `tid` are the line's) and at session start. The marker is
 * written before the spawn, so a second hook that finds the server up in the
 * same moment mostly sees it; one that does not starts a replayer that finds
 * the spool claimed by the first (claimOf) and exits having posted nothing.
 * The replayer runs without the off-record gate's flag and the session rule's
 * roots: it checks each line's session itself (replayWrites).
 */
export function startReplay({
  tmp = os.tmpdir(),
  now = Date.now(),
  spawn = spawnDetached,
  srv = "",
  tid = "",
  orphans = false,
} = {}) {
  try {
    srv ||= resolveServerUrl();
    const orphan = orphans && ownFiles(tmp, CLAIM_RE).some(({ st }) => claimStale(st, now));
    if (!tid && !orphan && !ownFilesAnyLinks(tmp, SPOOL_RE).length) return false;
    tid ||= tokenId(resolveToken());
    if (!tid || !(orphan || fs.existsSync(spoolPath(srv, tid, tmp)))) return false;
    const marker = tmpStatePath("write-spool-replayed", `${srv}|${tid}`, { tmp });
    const age = now - Number(readJsonFile(marker, {}).ts);
    // A marker from the future was written before the clock was set back: it holds off nothing.
    if (age >= 0 && age < REPLAY_EVERY_MS) return false;
    writeJsonFile(marker, { ts: now });
    const env = {
      ...process.env,
      LOOM_CLIENT: hookClient(),
      LOOM_HOOK_TIMEOUT_MS: String(Math.max(REPLAY_POST_MS, requestTimeoutMs())),
    };
    delete env.LOOM_GATE_OFF;
    delete env[PROTECTION_ENV];
    delete env[SHELL_ROOT_ENV];
    return spawn([REPLAYER], JSON.stringify({ v: 1 }), { kind: "write-replay", env, tmp });
  } catch {
    return false;
  }
}

/**
 * Take this user's spool and claim files, of any server and token, last
 * written more than MAX_AGE_MS ago: each is claimed by rename, its lines older
 * than MAX_AGE_MS are counted as `expired` drops of the identity each names
 * (the files of another token or server are never replayed from here, so
 * nothing else would end them), the other lines go back to their spools, and
 * only the claim is removed, so a line appended meanwhile is never lost. A drop
 * count file whose every reason's `ts` (its mtime when none is readable) is
 * older than MAX_AGE_MS is removed, as spoolBacklog forgets it, and so is a
 * temporary file of a drop count or of a write-back a minute old. A claim
 * younger than CLAIM_STALE_MS (by ctime) is left to its owner, as replayWrites
 * leaves it. A file written within that time is taken too when a line of it is
 * older (a spool of another token mixes ages): its old lines are counted and
 * its fresh ones stay. It costs a few directory listings, a stat each and a read
 * of each spool and claim file.
 * Returns how many old spool files it took; never throws.
 */
export function sweepExpiredSpools({ tmp = os.tmpdir(), now = Date.now() } = {}) {
  let removed = 0;
  try {
    // Before the loop, so a count it writes now (ts = now) is never taken for old.
    for (const { file, st } of ownFiles(tmp, DROPS_RE)) {
      const d = readJsonFile(file, {});
      const ts = Math.max(0, ...DROP_KEYS.map((k) => dropOf(d[k]).ts));
      if ((ts > 0 ? ts : st.mtimeMs) <= now - MAX_AGE_MS) removeFile(file);
    }
    // A write-back stopped after its link left the temporary name sharing the spool's file, which
    // refuses every append and read until a name goes: unlinking the temporary one is safe.
    for (const { file, st } of ownFilesAnyLinks(tmp, SPOOL_TMP_RE)) {
      if (now - st.mtimeMs >= TMP_STALE_MS) removeFile(file);
    }
    // Across files: a spool and a claim can hold one write, which is one drop. Spools go
    // first: restore would count a spool's expired lines when it puts a claim's fresh ones back.
    const counted = new Set();
    for (const { name, file, st } of [...ownFiles(tmp, SPOOL_RE), ...ownFiles(tmp, CLAIM_RE)]) {
      // A young claim (ctime, the rename's) is a live replayer's or trim's: taking it counts its lines twice.
      if (CLAIM_RE.test(name) && !claimStale(st, now)) continue;
      // A file written today can still hold a line a day old.
      if (now - st.mtimeMs <= MAX_AGE_MS && !holdsOldLine(file, now)) continue;
      const taken = claimOf(file, tmp);
      if (!taken) continue;
      const read = claimLines(taken);
      if (!read) continue; // unreadable: the claim stays, and a later sweep takes it over
      const fresh = [];
      const ids = new Map();
      for (const l of read.map(parsed).filter(Boolean)) {
        if (now - l.ts <= MAX_AGE_MS) {
          fresh.push(l);
          continue;
        }
        if (counted.has(idOf(l))) continue;
        counted.add(idOf(l));
        const id = `${l.line.srv}|${l.line.tid}`;
        ids.set(id, { srv: l.line.srv, tid: l.line.tid, n: (ids.get(id)?.n ?? 0) + 1 });
      }
      restore(fresh, { tmp, now });
      for (const { srv, tid, n } of ids.values()) addDrops(srv, tid, { expired: n }, { tmp, now });
      if (removeFile(taken)) removed += 1;
    }
  } catch {
    /* an unreadable tmp: the next session start sweeps */
  }
  return removed;
}
