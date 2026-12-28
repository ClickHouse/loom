import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { assertMode } from "./host-env.mjs";
import {
  appendCited,
  bodyOf,
  dispatchFlush,
  jobPath,
  listSaved,
  outcomeOf,
  reasonOf,
  reportFor,
  runFlushJob,
  runReport,
  spawnDetached,
} from "../lib/flush-job.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import { rowPost } from "../lib/repo-row.mjs";
import { derivationRefusedIn } from "../lib/run-citation.mjs";
import { removeFile, sessionStatePath } from "../lib/tmp-state.mjs";

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushjob-"));
/** A post's answer as requestJson gives it. */
const answer = (status, body = null, code) => ({ status, body, ...(code === undefined ? {} : { code }) });
const stored = answer(200, { stored: true });

function memCursor(initial = {}) {
  const files = { ...initial };
  return { files, read: (p) => files[p] ?? "", write: (p, n) => (files[p] = String(n)) };
}

test("job files carry the names the client status check counts", () => {
  assert.match(path.basename(jobPath("flush", "/t")), /^loom-flush-\d{13}-\d+\.json$/);
  assert.match(path.basename(jobPath("record-Stop", "/t")), /^loom-record-Stop-\d{13}-\d+\.json$/);
});

test("jobs one process hands off in the same millisecond get files of their own", () => {
  const dir = tmp();
  const jobs = [];
  const spawnImpl = (cmd, args) => {
    jobs.push(args.at(-1));
    const child = new EventEmitter();
    child.unref = () => {};
    return child;
  };
  for (let i = 0; i < 50; i++) dispatchFlush({ posts: [{ op: "x", body: { i } }] }, { spawnImpl, tmp: dir });
  assert.equal(new Set(jobs).size, 50);
  assert.deepEqual(
    jobs.map((job) => JSON.parse(fs.readFileSync(job, "utf8")).posts[0].body.i),
    [...Array(50).keys()],
  );
});

test("dispatchFlush writes the job and spawns the flusher detached with the request bound and client", () => {
  const dir = tmp();
  const calls = [];
  const spawnImpl = (cmd, args, opts) => {
    calls.push({ cmd, args, opts });
    const child = new EventEmitter();
    child.unref = () => {};
    return child;
  };
  assert.equal(dispatchFlush({ posts: [{ op: "x", body: {} }] }, { timeoutMs: 1234, spawnImpl, tmp: dir }), true);
  assert.equal(calls.length, 1);
  assert.match(calls[0].args[0], /hooks[\\/]loom-flush\.mjs$/);
  assert.equal(calls[0].opts.detached, true);
  assert.equal(calls[0].opts.windowsHide, true);
  assert.equal(calls[0].opts.env.LOOM_HOOK_TIMEOUT_MS, "1234");
  // The flusher's arguments name no client: the session rule it applies is the hook's.
  assert.equal(calls[0].opts.env.LOOM_CLIENT, hookClient());
  const job = JSON.parse(fs.readFileSync(calls[0].args[1], "utf8"));
  assert.deepEqual(job, { posts: [{ op: "x", body: {} }] });
});

test("spawnDetached writes a private job file and names it last, to a process with no inherited stdio", () => {
  const dir = tmp();
  const calls = [];
  const spawnImpl = (cmd, args, opts) => {
    calls.push({ cmd, args, opts });
    const child = new EventEmitter();
    child.unref = () => {};
    return child;
  };
  const handOff = { kind: "record-Stop", env: { A: "1" }, spawnImpl, tmp: dir };
  assert.equal(spawnDetached(["/x/hook.mjs", "Stop", "-"], "payload text", handOff), true);
  const [{ cmd, args, opts }] = calls;
  assert.equal(cmd, process.execPath);
  assert.deepEqual(args.slice(0, 3), ["/x/hook.mjs", "Stop", "-"]);
  assert.equal(path.dirname(args[3]), dir);
  assert.match(path.basename(args[3]), /^loom-record-Stop-\d{13}-\d+\.json$/);
  assert.equal(fs.readFileSync(args[3], "utf8"), "payload text");
  assertMode(args[3], 0o600);
  assert.deepEqual(
    { detached: opts.detached, stdio: opts.stdio, env: opts.env },
    { detached: true, stdio: "ignore", env: { A: "1" } },
  );
});

test("a spawn that throws leaves no job behind; a later spawn error does not crash the hook", () => {
  const dir = tmp();
  const throwing = () => {
    throw new Error("EAGAIN");
  };
  assert.equal(dispatchFlush({ posts: [] }, { spawnImpl: throwing, tmp: dir }), false);
  assert.deepEqual(fs.readdirSync(dir), []);
  const child = new EventEmitter();
  child.unref = () => {};
  assert.equal(dispatchFlush({ posts: [] }, { spawnImpl: () => child, tmp: dir }), true);
  assert.doesNotThrow(() => child.emit("error", new Error("spawn failed")));
});

test("appends advance the cursor only when every one landed", async () => {
  const job = { appends: [{ msg_id: "a" }, { msg_id: "b" }], cursorPath: "/c", advanceTo: 99 };
  const ok = memCursor({ "/c": "10" });
  assert.deepEqual(await runFlushJob(job, { post: async () => stored, cursor: ok }), {
    postsOk: false,
    appendsOk: true,
    outcomes: [],
    results: [],
  });
  assert.equal(ok.files["/c"], "99");
  const partial = memCursor({ "/c": "10" });
  let n = 0;
  await runFlushJob(job, { post: async () => (n++ ? answer(500) : stored), cursor: partial });
  assert.equal(partial.files["/c"], "10", "one failed append keeps the cursor for a retry");
  const thrown = memCursor({ "/c": "10" });
  await runFlushJob(job, { post: async () => Promise.reject(new Error("boom")), cursor: thrown });
  assert.equal(thrown.files["/c"], "10");
});

test("a batch's turns reach the server in transcript order, so a reply is never stamped before its prompt", async () => {
  // The server stamps a turn when its append arrives. The prompt's request
  // takes 3 ms to arrive and its reply's 1 ms: sent side by side, the reply
  // would be stamped 2 ms before its own prompt.
  const arrival = { prompt: 3, reply: 1 };
  const stamped = [];
  const post = (_op, body) =>
    new Promise((resolve) =>
      setTimeout(() => {
        stamped.push(body.msg_id);
        resolve(stored);
      }, arrival[body.msg_id]),
    );
  const job = { appends: [{ msg_id: "prompt" }, { msg_id: "reply" }], cursorPath: "/c", advanceTo: 9 };
  const cursor = memCursor({ "/c": "0" });
  assert.equal((await runFlushJob(job, { post, cursor })).appendsOk, true);
  assert.deepEqual(stamped, ["prompt", "reply"]);
  assert.equal(cursor.files["/c"], "9");
});

test("the first failed append ends the batch, so a re-send never lands a later turn first", async () => {
  const sent = [];
  const post = async (_op, body) => (sent.push(body.msg_id), body.msg_id === "b" ? answer(0, null, "TIMEOUT") : stored);
  const job = { appends: [{ msg_id: "a" }, { msg_id: "b" }, { msg_id: "c" }], cursorPath: "/c", advanceTo: 9 };
  const cursor = memCursor({ "/c": "0" });
  assert.equal((await runFlushJob(job, { post, cursor })).appendsOk, false);
  assert.deepEqual(sent, ["a", "b"]);
  assert.equal(cursor.files["/c"], "0");
});

test("no append starts after appendsStartBy, and the cursor stays for the next Stop", async () => {
  const sent = [];
  const slow = (_op, body) =>
    new Promise((resolve) => {
      sent.push(body.msg_id);
      setTimeout(() => resolve(stored), 40);
    });
  const job = { appends: [{ msg_id: "a" }, { msg_id: "b" }], cursorPath: "/c", advanceTo: 9 };
  const cursor = memCursor({ "/c": "0" });
  const result = await runFlushJob(job, { post: slow, cursor, appendsStartBy: Date.now() + 20 });
  assert.equal(result.appendsOk, false);
  assert.deepEqual(sent, ["a"]);
  assert.equal(cursor.files["/c"], "0");
});

test("appends still read reply bodies, and the recording note gets them", async () => {
  const seen = [];
  await runFlushJob(
    { appends: [{ org: "o", namespace: "n" }] },
    {
      post: async () => answer(200, { stored: false, reason: "logging_disabled" }),
      cursor: memCursor(),
      noteRecording: (a, r) => seen.push([a, r]),
    },
  );
  assert.deepEqual(seen, [[[{ org: "o", namespace: "n" }], [{ stored: false, reason: "logging_disabled" }]]]);
});

test("outcomeOf classes every row of the table", () => {
  const loom = (code, extra = {}) => ({ detail: { code, message: "m", ...extra } });
  for (const [res, want] of [
    [answer(200, { ok: true }), "ok"],
    [answer(201, []), "ok"],
    [answer(200), "unknown"], // a 2xx whose body the bound cut off
    [answer(400, loom("VALIDATION")), "refused"],
    [answer(401, { detail: "no" }), "refused"],
    [answer(429), "refused"],
    [answer(307), "refused"], // a redirect is never followed
    [answer(503, loom("EXTRACTION_QUEUE_UNAVAILABLE")), "unknown"],
    [answer(503, loom("BACKEND_UNAVAILABLE", { outcome_unknown: true })), "unknown"],
    [answer(503, loom("BACKEND_UNAVAILABLE", { outcome_unknown: false })), "refused"],
    [answer(500, loom("INTERNAL")), "refused"],
    [answer(502), "unknown"],
    [answer(500, { ok: true }), "unknown"], // no Loom error body: a proxy may have forwarded it
    [answer(504, { detail: "gateway" }), "unknown"],
    ...[
      "ECONNREFUSED",
      "ENOTFOUND",
      "EAI_AGAIN",
      "ENETUNREACH",
      "EHOSTUNREACH",
      "ENETDOWN",
      "EHOSTDOWN",
      "OFF_RECORD",
      "NO_TOKEN",
    ].map((code) => [answer(0, null, code), "unreached"]),
    [answer(0, null, "CLIENT_ERROR"), "unreached"],
    // Node refused the server URL or a header before it opened a connection.
    ...[
      "ERR_INVALID_URL",
      "ERR_INVALID_PROTOCOL",
      "ERR_INVALID_CHAR",
      "ERR_INVALID_HTTP_TOKEN",
      "ERR_HTTP_INVALID_HEADER_VALUE",
    ].map((code) => [answer(0, null, code), "unreached"]),
    [answer(0, null, "CERT_HAS_EXPIRED"), "unreached"],
    [answer(0, null, "ERR_TLS_CERT_ALTNAME_INVALID"), "unreached"],
    [answer(0, null, "ERR_SSL_WRONG_VERSION_NUMBER"), "unreached"],
    [answer(0, null, "DEPTH_ZERO_SELF_SIGNED_CERT"), "unreached"],
    [answer(0, null, "UNABLE_TO_VERIFY_LEAF_SIGNATURE"), "unreached"],
    [answer(0, null, "TIMEOUT"), "unknown"],
    [answer(0, null, "ECONNRESET"), "unknown"],
    [answer(0, null, "EPIPE"), "unknown"],
    [answer(0, null, ""), "unknown"],
    [null, "unknown"],
  ]) {
    assert.equal(outcomeOf(res), want, JSON.stringify(res));
  }
  assert.deepEqual(bodyOf(answer(200, { ok: 1 })), { ok: 1 });
  assert.equal(bodyOf(answer(422, { detail: { code: "X" } })), null);
});

/** A job whose sender moved its cursor from 20 to 50. */
const windowJob = (op = "memory.set_from_messages") => ({
  posts: [{ op, body: { a: 1 } }],
  cursorPath: "/b",
  advanceTo: 50,
  rollbackTo: 20,
});

test("an unknown post keeps the moved cursor", async () => {
  for (const res of [answer(0, null, "TIMEOUT"), answer(0, null, "ECONNRESET"), answer(502), answer(200)]) {
    const cursor = memCursor({ "/b": "50" });
    const r = await runFlushJob(windowJob(), { post: async () => res, cursor });
    assert.deepEqual([r.postsOk, r.outcomes, cursor.files["/b"]], [false, ["unknown"], "50"], JSON.stringify(res));
  }
});

test("a refused or unreached post rolls the cursor back", async () => {
  for (const res of [answer(422, { detail: { code: "X" } }), answer(0, null, "ECONNREFUSED")]) {
    const cursor = memCursor({ "/b": "50" });
    await runFlushJob(windowJob(), { post: async () => res, cursor });
    assert.equal(cursor.files["/b"], "20", JSON.stringify(res));
  }
  // A post that threw before it was sent never reached the server either.
  const thrown = memCursor({ "/b": "50" });
  const r = await runFlushJob(windowJob(), { post: async () => Promise.reject(new Error("boom")), cursor: thrown });
  assert.deepEqual(r.results, [answer(0, null, "CLIENT_ERROR")]);
  assert.equal(thrown.files["/b"], "20");
  const landed = memCursor({ "/b": "50" });
  assert.equal((await runFlushJob(windowJob(), { post: async () => stored, cursor: landed })).postsOk, true);
  assert.equal(landed.files["/b"], "50");
});

test("no rollback once a later job moved the cursor", async () => {
  const movedOn = memCursor({ "/b": "80" });
  await runFlushJob(windowJob(), { post: async () => answer(400, { detail: { code: "X" } }), cursor: movedOn });
  assert.equal(movedOn.files["/b"], "80");
  // SessionEnd removed the cursor while the post was in flight.
  const ended = memCursor({});
  await runFlushJob(windowJob(), { post: async () => answer(0, null, "ECONNREFUSED"), cursor: ended });
  assert.equal(ended.files["/b"], undefined);
});

test("a brief job keeps the moved cursor on unknown and rolls back on refused", async () => {
  const job = windowJob("session.brief_save");
  const unknown = memCursor({ "/b": "50" });
  const maybeKept = { detail: { code: "BACKEND_UNAVAILABLE", message: "m", outcome_unknown: true } };
  await runFlushJob(job, { post: async () => answer(503, maybeKept), cursor: unknown });
  assert.equal(unknown.files["/b"], "50");
  const refused = memCursor({ "/b": "50" });
  const overloaded = { detail: { code: "OVERLOADED", message: "m" } };
  await runFlushJob(job, { post: async () => answer(503, overloaded), cursor: refused });
  assert.equal(refused.files["/b"], "20");
});

/** A refusal for want of a run, as the server answers a write that cites none. */
const noRun = answer(422, {
  detail: { code: "VALIDATION_FAILED", message: "m", reason: "derivation_required", setting: "label_person_writes" },
});
/** The bot rules' refusal of a write that declares nothing: it names no setting. */
const undeclared = answer(422, { detail: { code: "VALIDATION_FAILED", message: "m", reason: "derivation_required" } });
const unknownRun = answer(422, { detail: { code: "VALIDATION_FAILED", message: "m", reason: "derivation_unknown" } });
const CODEX = { run: "", cause: "no_run_client" };
let refusedSessions = 0;
/** A session of its own, and its state removed once `fn` has run. */
async function inSession(fn) {
  const sid = `flush-refused-${process.pid}-${++refusedSessions}`;
  try {
    await fn(sid);
  } finally {
    removeFile(sessionStatePath("derivation", sid, { ext: ".jsonl" }));
  }
}

/** A brief window job of session `sid`, into `team`, whose body cites `run` ("" for none). */
function briefJob(sid, { run = "", cause = run ? "" : "no_run_client" } = {}) {
  const job = { ...windowJob("session.brief_save"), derivation: { session_id: sid, cause } };
  job.posts[0].body = { org: "o", namespace: "team", ...(run ? { derived_from_run: run } : {}) };
  return job;
}

test("a brief refused for want of a run keeps the moved cursor and is noted for the session", async () => {
  await inSession(async (sid) => {
    const cursor = memCursor({ "/b": "50" });
    const r = await runFlushJob(briefJob(sid), { post: async () => noRun, cursor });
    assert.deepEqual([r.outcomes, cursor.files["/b"]], [["refused"], "50"]);
    assert.equal(derivationRefusedIn(sid, "session.brief_save", "team", CODEX), true);
    // Only that op stops: the session's turns still go to the namespace.
    assert.equal(derivationRefusedIn(sid, "conversation.append", "team", CODEX), false);
  });
  // A job that names no session passes the window too, and notes nothing.
  const cursor = memCursor({ "/b": "50" });
  await runFlushJob(windowJob("session.brief_save"), { post: async () => noRun, cursor });
  assert.equal(cursor.files["/b"], "50");
});

test("a brief held for the fleet, or refused for another reason, rolls back for the next Stop", async () => {
  for (const res of [
    answer(503, { detail: { code: "OVERLOADED", message: "m", reason: "rollout_incomplete", retry_after_s: 30 } }),
    unknownRun,
    undeclared,
  ]) {
    await inSession(async (sid) => {
      const cursor = memCursor({ "/b": "50" });
      await runFlushJob(briefJob(sid), { post: async () => res, cursor });
      assert.equal(cursor.files["/b"], "20", res.body.detail.reason);
      assert.equal(derivationRefusedIn(sid, "session.brief_save", "team", CODEX), false);
    });
  }
});

test("a brief whose cited run the server has no record of goes once more without it", async () => {
  await inSession(async (sid) => {
    const sent = [];
    const answers = [unknownRun, stored];
    const post = async (_op, body) => (sent.push(body.derived_from_run ?? ""), answers.shift());
    const cursor = memCursor({ "/b": "50" });
    const r = await runFlushJob(briefJob(sid, { run: `cc-${sid}` }), { post, cursor });
    assert.deepEqual([sent, r.outcomes, cursor.files["/b"]], [[`cc-${sid}`, ""], ["ok"], "50"]);
    // Refused again without it, for want of a run: final, and noted as the run the server does not know.
    answers.push(unknownRun, noRun);
    await runFlushJob(briefJob(sid, { run: "cc-other" }), { post, cursor });
    assert.equal(cursor.files["/b"], "50");
    assert.equal(derivationRefusedIn(sid, "session.brief_save", "team", { run: "", cause: "run_unknown" }), true);
  });
});

test("a repository row whose labels: [] the bot rules refuse is stored without it", async () => {
  const held = { asked: { org: "o", namespace: "team", agent: "a", memory_key: "repo:x" }, repo: "x", row: null };
  // A bot token that read another namespace: the declaration is refused, naming it.
  const outside = answer(422, {
    detail: { code: "VALIDATION_FAILED", message: "m", reason: "derivation_required", namespaces: ["other"] },
  });
  const sent = [];
  const post = async (_op, body) => (sent.push(body.labels), body.labels ? outside : stored);
  const r = await runFlushJob({ posts: [rowPost(held, "{}", "test-cost", [])] }, { post, cursor: memCursor() });
  assert.deepEqual([r.outcomes, sent], [["ok"], [[], undefined]]);
});

/** A capture held for review that the session's per-item reads attribute, as the server refuses it. */
const heldApart = answer(403, {
  detail: { code: "AUTH_INSUFFICIENT", message: "send it without proposed", reason: "review_required" },
});

test("a capture refused for review because per-item reads attribute it goes once more, kept, without proposed", async () => {
  const job = windowJob();
  job.posts[0].body = { org: "o", namespace: "mine", proposed: true, expire_offered_before: "2026-01-01" };
  const sent = [];
  const post = async (_op, body) => (sent.push({ ...body }), body.proposed ? heldApart : stored);
  const cursor = memCursor({ "/b": "50" });
  const r = await runFlushJob(job, { post, cursor });
  // `proposed` goes and the facts stay in the person's own scope, however the reads settle
  // by then; the expiry of the writer's waiting memories still applies.
  assert.deepEqual(
    sent.map((b) => [b.proposed, b.per_item_outcome, b.expire_offered_before]),
    [
      [true, undefined, "2026-01-01"],
      [undefined, "kept", "2026-01-01"],
    ],
  );
  assert.deepEqual([r.outcomes, cursor.files["/b"]], [["ok"], "50"]);
  // Refused again, the window rolls back for the next Stop; another op is not resent.
  const again = memCursor({ "/b": "50" });
  await runFlushJob(job, { post: async () => heldApart, cursor: again });
  assert.equal(again.files["/b"], "20");
  const other = windowJob("session.brief_save");
  other.posts[0].body = { org: "o", namespace: "mine", proposed: true };
  let asked = 0;
  await runFlushJob(other, { post: async () => (asked++, heldApart), cursor: memCursor({ "/b": "50" }) });
  assert.equal(asked, 1);
});

/** A 503 refusal for now, as the server answers a capture that stored nothing and can pass
 *  after `seconds`: the op is not idempotent, so every 5xx body names `retryable`. */
const refusedFor = (reason, seconds, extra = {}) => {
  const code = reason === "derivation_pending" ? "BACKEND_UNAVAILABLE" : "OVERLOADED";
  const detail = { code, message: "later", reason, retry_after_s: seconds, retryable: true, ...extra };
  return answer(503, { detail });
};

test("a session's last window refused for now goes again after the wait the server names", async () => {
  const lastWindow = () => ({ posts: [{ op: "memory.set_from_messages", body: { a: 1 } }] });
  let clock = 0;
  const waits = [];
  const sleep = async (ms) => (waits.push(ms), (clock += ms));
  const timed = { now: () => clock, sleep, resendBy: 60_000 };
  // An earlier window still queued for the session, then reads not yet recorded.
  const answers = [refusedFor("windows_queued", 15), refusedFor("derivation_pending", 5), stored];
  const r = await runFlushJob(lastWindow(), { post: async () => answers.shift(), cursor: memCursor(), ...timed });
  assert.deepEqual([r.outcomes, waits], [["ok"], [15_000, 5_000]]);
  // A wait past the bound, a refusal marked final (one after the call stored its turns) and
  // a window with a cursor to put back go once.
  for (const [job, res] of [
    [lastWindow(), refusedFor("rollout_incomplete", 60)],
    [lastWindow(), refusedFor("derivation_pending", 5, { retryable: false })],
    [windowJob(), refusedFor("windows_queued", 15)],
  ]) {
    let asked = 0;
    const cursor = memCursor({ "/b": "50" });
    const out = await runFlushJob(job, { post: async () => (asked++, res), cursor, ...timed });
    assert.deepEqual([asked, out.outcomes], [1, ["refused"]], JSON.stringify(res.body));
  }
});

test("turns refused for want of a run move the cursor past them, unsent again, and are noted", async () => {
  await inSession(async (sid) => {
    const sent = [];
    const appends = ["a", "b", "c"].map((msg_id) => ({ org: "o", namespace: "team", thread_id: sid, msg_id }));
    const job = { appends, cursorPath: "/c", advanceTo: 9, derivation: { session_id: sid, cause: "ledger_off" } };
    const post = async (_op, body) => (sent.push(body.msg_id), body.msg_id === "a" ? stored : noRun);
    const cursor = memCursor({ "/c": "0" });
    const r = await runFlushJob(job, { post, cursor });
    assert.deepEqual([r.appendsOk, sent, cursor.files["/c"]], [false, ["a", "b"], "9"]);
    assert.equal(derivationRefusedIn(sid, "conversation.append", "team", { run: "", cause: "ledger_off" }), true);
  });
  // Turns held for the fleet, or refused under the bot rules, keep the cursor: the next Stop sends them again.
  for (const res of [
    answer(503, { detail: { code: "OVERLOADED", message: "m", reason: "rollout_incomplete" } }),
    undeclared,
  ]) {
    const cursor = memCursor({ "/c": "0" });
    await runFlushJob(
      { appends: [{ namespace: "team", msg_id: "a" }], cursorPath: "/c", advanceTo: 9 },
      { post: async () => res, cursor },
    );
    assert.equal(cursor.files["/c"], "0", res.body.detail.reason);
  }
});

test("a turn refused for good is passed over: the later turns are sent and the cursor moves", async () => {
  const refusals = [
    answer(422, { detail: { code: "VALIDATION_FAILED", message: "m", reason: "per_item_label_over_limit" } }),
    answer(422, { detail: { code: "VALIDATION_FAILED", message: "m", reason: "label_too_wide" } }),
    answer(422, { detail: { code: "VALIDATION_FAILED", message: "m", reason: "person_entry_user" } }),
    answer(503, {
      detail: { code: "BACKEND_UNAVAILABLE", message: "m", reason: "derivation_pending", retryable: false },
    }),
  ];
  for (const refusal of refusals) {
    const sent = [];
    const appends = ["a", "b", "c"].map((msg_id) => ({ namespace: "team", msg_id }));
    const post = async (_op, body) => (sent.push(body.msg_id), body.msg_id === "b" ? refusal : stored);
    const cursor = memCursor({ "/c": "0" });
    const r = await runFlushJob({ appends, cursorPath: "/c", advanceTo: 9 }, { post, cursor });
    const reason = refusal.body.detail.reason;
    assert.deepEqual([r.appendsOk, sent, cursor.files["/c"]], [true, ["a", "b", "c"], "9"], reason);
  }
  // A refusal a resend may pass keeps the cursor and ends the batch: the next Stop sends it again.
  const pending = answer(503, { detail: { code: "BACKEND_UNAVAILABLE", message: "m", reason: "derivation_pending" } });
  const sent = [];
  const post = async (_op, body) => (sent.push(body.msg_id), body.msg_id === "a" ? pending : stored);
  const cursor = memCursor({ "/c": "0" });
  const appends = ["a", "b"].map((msg_id) => ({ namespace: "team", msg_id }));
  await runFlushJob({ appends, cursorPath: "/c", advanceTo: 9 }, { post, cursor });
  assert.deepEqual([sent, cursor.files["/c"]], [["a"], "0"]);
});

test("turns that cite a run the server has no record of land without it, and the cursor moves", async () => {
  await inSession(async (sid) => {
    const sent = [];
    const appends = ["a", "b"].map((msg_id) => ({ namespace: "team", msg_id, derived_from_run: `cc-${sid}` }));
    const job = { appends, cursorPath: "/c", advanceTo: 9, derivation: { session_id: sid, cause: "" } };
    const post = async (_op, body) => {
      sent.push(`${body.msg_id}:${body.derived_from_run ?? ""}`);
      return body.derived_from_run ? unknownRun : stored;
    };
    const cursor = memCursor({ "/c": "0" });
    const r = await runFlushJob(job, { post, cursor });
    // The second turn is not sent with the run again: the session cites it no more.
    assert.deepEqual([r.appendsOk, sent, cursor.files["/c"]], [true, [`a:cc-${sid}`, "a:", "b:"], "9"]);
  });
});

test("the conversation hook's own sends, when no flusher starts, settle each answer as the flusher's do", async () => {
  await inSession(async (sid) => {
    const sent = [];
    const appends = ["a", "b"].map((msg_id) => ({ namespace: "team", msg_id, derived_from_run: `cc-${sid}` }));
    const post = async (_op, body) => {
      sent.push(`${body.msg_id}:${body.derived_from_run ?? ""}`);
      return body.derived_from_run ? unknownRun : noRun;
    };
    const out = await appendCited(appends, post, { session_id: sid, cause: "" });
    // Sent once more without the run the server has no record of, then refused for want of one: the batch ends.
    assert.deepEqual([out, sent], [{ replies: [], refused: true }, [`a:cc-${sid}`, "a:"]]);
    assert.equal(derivationRefusedIn(sid, "conversation.append", "team", { run: "", cause: "run_unknown" }), true);
  });
});

test("the lease is released after the post and the rollback, and a post carries its headers", async () => {
  const order = [];
  const cursor = { read: () => "50", write: (_p, n) => order.push(`write ${n}`) };
  const post = async (_op, _body, headers) => (order.push(`post ${headers?.["x-loom-hook-name"]}`), answer(400));
  const release = (p, id) => order.push(`release ${p} ${id}`);
  const job = { ...windowJob(), posts: [{ op: "x.y", body: {}, headers: { "x-loom-hook-name": "h" } }] };
  await runFlushJob({ ...job, lease: { path: "/l", id: "abc" } }, { post, cursor, release });
  assert.deepEqual(order, ["post h", "write 20", "release /l abc"]);
  // A job without a lease, or with a malformed one, releases nothing.
  order.length = 0;
  await runFlushJob({ ...job, lease: { path: 1, id: "abc" } }, { post, cursor, release });
  assert.deepEqual(order, ["post h", "write 20"]);
});

test("malformed jobs deliver nothing", async () => {
  const calls = [];
  const post = async (op) => (calls.push(op), {});
  await runFlushJob({ posts: [null, { op: 1, body: {} }, { op: "x" }], appends: "no" }, { post, cursor: memCursor() });
  await runFlushJob(null, { post, cursor: memCursor() });
  assert.deepEqual(calls, []);
});

// --- a save's report -------------------------------------------------------

const T0 = 1_700_000_000_000;
const SAVE_ID = "abcabcabcabc";
const window = { org: "o", namespace: "coding", agent: "claude-code", session_id: "s1", run_id: "r1", messages: [] };
const SAVE_HEADERS = { "x-loom-hook-name": "loom-save" };

/** A save's job, whose notices go to a fresh file; `events()` reads them back. */
function saveJob(report = reportFor(SAVE_ID, window)) {
  const file = path.join(tmp(), "loom-notices-test.jsonl");
  return {
    job: {
      posts: [{ op: "memory.set_from_messages", body: window, headers: SAVE_HEADERS }],
      notice: { path: file, id: SAVE_ID },
      report,
    },
    events: () =>
      fs.existsSync(file)
        ? fs
            .readFileSync(file, "utf8")
            .trim()
            .split("\n")
            .map((l) => JSON.parse(l))
        : [],
  };
}

/** A post answering each op from `answers[op]` (a function of the body), recording every call. */
function fakePost(answers) {
  const calls = [];
  const post = async (op, body, headers, timeoutMs) => {
    calls.push({ op, body, headers, timeoutMs });
    return answers[op](body);
  };
  return { calls, post };
}

/** A clock whose sleep moves it on, recording each sleep. */
function fakeClock() {
  const clock = { t: T0, sleeps: [] };
  clock.now = () => clock.t;
  clock.sleep = async (ms) => {
    clock.sleeps.push(ms);
    clock.t += ms;
  };
  return clock;
}

const row = (memory_key, value, extra = {}) => ({ memory_key, value, status: "active", ...extra });
const listed = (...entries) => answer(200, { entries, truncated: false });
const report = (job, result, post, clock = fakeClock(), deadline = T0 + 600_000) =>
  runReport(job, result, { post, now: clock.now, sleep: clock.sleep, deadline });

test("an inline ok lists by the save tag and writes done", async () => {
  const { job, events } = saveJob();
  const { calls, post } = fakePost({
    "memory.list": () => listed(row("k1", "Use one header a line"), row("k2", "Held", { status: "proposed" })),
  });
  await report(job, answer(200, { written: ["k1"] }), post);
  assert.deepEqual(events(), [
    {
      e: "done",
      id: SAVE_ID,
      n: 1,
      proposed: 1,
      titles: [{ t: "Use one header a line", scope: "" }],
      keys: ["k1"],
      at: T0,
    },
  ]);
  assert.deepEqual(calls, [
    {
      op: "memory.list",
      body: {
        org: "o",
        namespace: "coding",
        agent: "claude-code",
        session_id: "s1",
        tags: [`save:${SAVE_ID}`],
        include_proposed: true,
        limit: 50,
        preview_chars: 120,
      },
      headers: SAVE_HEADERS,
      timeoutMs: 15_000,
    },
  ]);
});

test("rows the write kept in the person's own memories are listed where its answer says, and counted by key", async () => {
  const home = { namespace: "coding", user_id: "u" };
  const kept = (memory_key) => ({ memory_key, withheld: { reason: "derived_from_mirror", kept_in: home } });
  const answer200 = answer(200, { written: [kept("k9"), { memory_key: "k1" }, kept("k8")] });
  // The server holds k1 under the window's identity and the kept rows under the person's user_id alone.
  const atHome = (b) => b.namespace === home.namespace && b.user_id === home.user_id;
  const server = (keptRows) => fakePost({ "memory.list": (b) => (atHome(b) ? keptRows : listed(row("k1", "B"))) });
  // The home's list returned the kept rows: they are among the kept rows, not more of them.
  let { job, events } = saveJob();
  const { calls, post } = server(listed(row("k9", "A"), row("k8", "C")));
  await report(job, answer200, post);
  const titles = ["B", "A", "C"].map((t) => ({ t, scope: "" }));
  assert.deepEqual(events(), [
    { e: "done", id: SAVE_ID, n: 3, proposed: 0, titles, keys: ["k1", "k9", "k8"], aside: 2, at: T0 },
  ]);
  const own = calls[0].body;
  assert.deepEqual(
    calls.map((c) => c.body),
    [own, { ...own, ...home }],
  );
  assert.equal("user_id" in own, false);
  // A list that reads no per-item row returned none of them: they are counted apart.
  ({ job, events } = saveJob());
  await report(job, answer200, server(listed()).post);
  assert.deepEqual(events(), [
    { e: "done", id: SAVE_ID, n: 1, proposed: 0, titles: [titles[0]], keys: ["k1"], unlisted: 2, at: T0 },
  ]);
  // A failed list of the home leaves the save's outcome unknown.
  ({ job, events } = saveJob());
  await report(job, answer200, server(answer(503, null)).post);
  assert.deepEqual(
    events().map((e) => e.e),
    ["unknown"],
  );
});

test("a write that kept its rows in the window's own identity is listed once", async () => {
  for (const [saveReport, kept_in] of [
    [reportFor(SAVE_ID, window), { namespace: "coding", user_id: "-" }],
    [reportFor(SAVE_ID, { ...window, user_id: "u" }), { namespace: "coding", user_id: "u" }],
  ]) {
    const { calls, post } = fakePost({ "memory.list": () => listed(row("k9", "A")) });
    const writeAnswer = { written: [{ memory_key: "k9", withheld: { reason: "derived_from_mirror", kept_in } }] };
    const found = await listSaved(post, saveReport, SAVE_HEADERS, writeAnswer);
    assert.deepEqual([found.n, found.aside, calls.length], [1, 1, 1], JSON.stringify(kept_in));
  }
});

test("the list body carries the window's identity and finds rows written under the capture's session_id", async () => {
  const { job, events } = saveJob();
  // The server holds the save's row under the capture's identity: a list
  // with another agent or session, or a wildcard, finds nothing.
  const { calls, post } = fakePost({
    "memory.list": (b) =>
      b.agent === window.agent && b.session_id === window.session_id && !Object.values(b).includes("*")
        ? listed(row("k1", "Kept"))
        : listed(),
  });
  await report(job, answer(200, {}), post);
  assert.deepEqual(
    events().map((e) => [e.e, e.n]),
    [["done", 1]],
  );
  assert.equal(calls.length, 1);
});

test("the list sends user_id only when the window body sent one", async () => {
  assert.equal("user_id" in reportFor(SAVE_ID, window), false);
  assert.deepEqual(reportFor(SAVE_ID, { ...window, user_id: "u1" }), {
    id: SAVE_ID,
    org: "o",
    namespace: "coding",
    agent: "claude-code",
    user_id: "u1",
    session_id: "s1",
  });
  const { calls, post } = fakePost({ "memory.list": () => listed() });
  await listSaved(post, reportFor(SAVE_ID, window), SAVE_HEADERS);
  await listSaved(post, reportFor(SAVE_ID, { ...window, user_id: "u1" }), SAVE_HEADERS);
  assert.equal("user_id" in calls[0].body, false);
  assert.equal(calls[1].body.user_id, "u1");
});

test("a deferred reply writes queued, polls status every 15 s, then lists", async () => {
  const { job, events } = saveJob();
  const states = ["pending", "held", "done"];
  const { calls, post } = fakePost({
    "memory.set_from_messages": () => answer(200, { deferred: true, queue_id: "q1", written: [] }),
    "memory.extraction_status_mine": (b) =>
      answer(200, { batches: [{ queue_id: b.queue_ids[0], status: states.shift() }] }),
    "memory.list": () => listed(row("k1", "Kept")),
  });
  const { results } = await runFlushJob(job, { post, cursor: memCursor() });
  assert.deepEqual(
    events().map((e) => [e.e, e.id, e.queue_id]),
    [["queued", SAVE_ID, "q1"]],
  );
  const clock = fakeClock();
  await report(job, results[0], post, clock);
  assert.deepEqual(clock.sleeps, [15_000, 15_000, 15_000]);
  const status = calls.filter((c) => c.op === "memory.extraction_status_mine");
  assert.deepEqual(status[0].body, { org: "o", namespace: "coding", queue_ids: ["q1"] });
  assert.deepEqual(
    status.map((c) => [c.headers, c.timeoutMs]),
    Array(3).fill([SAVE_HEADERS, 15_000]),
  );
  assert.deepEqual(
    events().map((e) => [e.e, e.n]),
    [
      ["queued", undefined],
      ["done", 1],
    ],
  );
});

test("a done batch whose list reads no per-item row and finds nothing writes unknown", async () => {
  const done = () => answer(200, { batches: [{ queue_id: "q1", status: "done" }] });
  for (const [perItem, entries, outcome] of [
    [false, [], ["unknown", undefined]],
    [false, [row("k1", "Kept")], ["done", 1]],
    ["own", [], ["done", 0]],
  ]) {
    const { job, events } = saveJob();
    const { post } = fakePost({ "memory.extraction_status_mine": done, "memory.list": () => listed(...entries) });
    const clock = fakeClock();
    await runReport(job, answer(200, { deferred: true, queue_id: "q1" }), {
      post,
      now: clock.now,
      sleep: clock.sleep,
      deadline: T0 + 600_000,
      perItem,
    });
    assert.deepEqual(
      events().map((e) => [e.e, e.n]),
      [outcome],
      String(perItem),
    );
  }
});

test("a failed batch, or a queue id the server does not know for the token, writes unknown at once", async () => {
  for (const status of [
    { batches: [{ queue_id: "q1", status: "failed" }], unknown: [] },
    { batches: [], unknown: ["q1"] },
  ]) {
    const { job, events } = saveJob();
    const { calls, post } = fakePost({ "memory.extraction_status_mine": () => answer(200, status) });
    await report(job, answer(200, { deferred: true, queue_id: "q1" }), post);
    assert.deepEqual(
      events().map((e) => e.e),
      ["unknown"],
    );
    assert.equal(calls.length, 1, "one status call and no list");
  }
});

test("a deferred save's status polls stop a request bound before the deadline, leaving one for the list", async () => {
  for (const [deadline, outcome] of [
    [T0 + 45_000, "done"],
    [T0 + 44_999, "unknown"],
  ]) {
    const { job, events } = saveJob();
    const states = ["running", "done"];
    const clock = fakeClock();
    const asked = [];
    const { post } = fakePost({
      "memory.extraction_status_mine": () => {
        asked.push(clock.t);
        return answer(200, { batches: [{ queue_id: "q1", status: states.shift() }] });
      },
      "memory.list": () => listed(row("k1", "Kept")),
    });
    await report(job, answer(200, { deferred: true, queue_id: "q1" }), post, clock, deadline);
    assert.ok(Math.max(...asked) <= deadline - 15_000, String(asked));
    assert.deepEqual(
      events().map((e) => e.e),
      [outcome],
    );
  }
});

test("an unknown outcome polls the list every 30 s and stops at the first rows", async () => {
  const { job, events } = saveJob();
  const pages = [listed(), answer(503), listed(row("k1", "Kept"))];
  const { calls, post } = fakePost({ "memory.list": () => pages.shift() });
  const clock = fakeClock();
  await report(job, answer(0, null, "TIMEOUT"), post, clock);
  assert.deepEqual(clock.sleeps, [30_000, 30_000, 30_000]);
  assert.equal(calls.length, 3);
  assert.deepEqual(
    events().map((e) => [e.e, e.n, e.at]),
    [["done", 1, T0 + 90_000]],
  );
});

test("polling stops at the deadline with unknown", async () => {
  const empty = saveJob();
  const lists = fakePost({ "memory.list": () => listed() });
  await report(empty.job, answer(502), lists.post, fakeClock(), T0 + 100_000);
  assert.equal(lists.calls.length, 3);
  assert.deepEqual(
    empty.events().map((e) => e.e),
    ["unknown"],
  );
  const waiting = saveJob();
  const status = fakePost({
    "memory.extraction_status_mine": () => answer(200, { batches: [{ queue_id: "q1", status: "running" }] }),
  });
  const clock = fakeClock();
  await report(waiting.job, answer(200, { deferred: true, queue_id: "q1" }), status.post, clock, T0 + 45_000);
  assert.deepEqual(clock.sleeps, [15_000, 15_000]);
  assert.deepEqual(
    waiting.events().map((e) => e.e),
    ["unknown"],
  );
  // An inline reply whose list fails is unknown too: nothing says what it kept.
  const failing = saveJob();
  await report(failing.job, answer(200, {}), fakePost({ "memory.list": () => answer(500) }).post);
  assert.deepEqual(
    failing.events().map((e) => e.e),
    ["unknown"],
  );
});

test("a refused post writes failed with the server's reason, redacted", async () => {
  const cases = [
    [
      answer(422, { detail: { code: "X", message: "bad token=sekrit123 in\n the  request" } }),
      "bad token=[redacted] in the request",
    ],
    [
      answer(403, { detail: { code: "FORBIDDEN", message: "Requires the writer role." } }),
      "Requires the writer role.",
      true,
    ],
    [answer(401, { detail: "Not authenticated" }), "Not authenticated", true],
    // A capture the review rule refuses is not the token's refusal.
    [
      answer(403, { detail: { code: "AUTH_INSUFFICIENT", message: "Held for review.", reason: "review_required" } }),
      "Held for review.",
    ],
    [answer(400, { detail: { code: "VALIDATION" } }), "VALIDATION"],
    [answer(404), "HTTP 404"],
    [answer(429, { detail: { code: "RATE_LIMITED", message: "slow down" } }), "too many requests"],
    [answer(500, { detail: { code: "INTERNAL", message: "x".repeat(200) } }), "x".repeat(120)],
    [answer(0, null, "ECONNREFUSED"), "could not reach the server"],
    [answer(0, null, "NO_TOKEN"), "no Loom token"],
    [answer(0, null, "OFF_RECORD"), "off the record"],
  ];
  for (const [res, reason, denied] of cases) {
    const { job, events } = saveJob();
    const { calls, post } = fakePost({});
    await report(job, res, post);
    assert.deepEqual(events(), [{ e: "failed", id: SAVE_ID, reason, ...(denied && { denied: true }), at: T0 }], reason);
    assert.equal(reasonOf(res), reason);
    assert.deepEqual(calls, [], "a failed save asks nothing more");
  }
});

test("every deferred memory reply writes queued once", async () => {
  const deferred = (queue_id) => async () => answer(200, { deferred: true, queue_id });
  // An automatic hand-off's job carries a notice and no report.
  const automatic = saveJob();
  delete automatic.job.report;
  await runFlushJob(automatic.job, { post: deferred("q2"), cursor: memCursor() });
  const save = saveJob();
  await runFlushJob(save.job, { post: deferred("q3"), cursor: memCursor() });
  assert.deepEqual(
    [automatic.events(), save.events()].map((evs) => evs.map((e) => [e.e, e.id, e.queue_id])),
    [[["queued", SAVE_ID, "q2"]], [["queued", SAVE_ID, "q3"]]],
  );
  // An inline reply, a refused one, and a job without a notice write none.
  const inline = saveJob();
  await runFlushJob(inline.job, { post: async () => answer(200, { written: [] }), cursor: memCursor() });
  const refused = saveJob();
  await runFlushJob(refused.job, { post: async () => answer(422, { queue_id: "q4" }), cursor: memCursor() });
  const { notice, ...noNotice } = saveJob().job;
  await runFlushJob(noNotice, { post: deferred("q5"), cursor: memCursor() });
  assert.deepEqual([inline.events(), refused.events(), fs.existsSync(notice.path)], [[], [], false]);
});

// --- a save never overtakes this session's queued window -------------------

/** A save job (saveJob) whose session's notices file holds `events` first. */
function orderedSaveJob(events) {
  const save = saveJob();
  save.job.posts[0].body = { ...window, defer: false };
  for (const ev of events) fs.appendFileSync(save.job.notice.path, `${JSON.stringify(ev)}\n`);
  return save;
}

const queued = (queue_id, at = Date.now()) => ({ e: "queued", id: "w0", queue_id, at });

test("a save posts deferred when this session has a queued window pending", async () => {
  const { job } = orderedSaveJob([queued("q-old", Date.now() - 1_900_000), queued("q0"), queued("q1")]);
  const { calls, post } = fakePost({
    "memory.extraction_status_mine": (b) =>
      answer(200, { batches: b.queue_ids.map((queue_id, i) => ({ queue_id, status: i ? "done" : "running" })) }),
    "memory.set_from_messages": () => answer(200, { deferred: true, queue_id: "q2" }),
  });
  await runFlushJob(job, { post, cursor: memCursor() });
  assert.deepEqual(
    calls.map((c) => c.op),
    ["memory.extraction_status_mine", "memory.set_from_messages"],
  );
  // One request, newest first, within the last 30 minutes only, with the save's headers.
  assert.deepEqual(calls[0].body, { org: "o", namespace: "coding", queue_ids: ["q1", "q0"] });
  assert.deepEqual([calls[0].headers, calls[0].timeoutMs], [SAVE_HEADERS, 15_000]);
  assert.equal(calls[1].body.defer, true);
});

test("a failed status call posts inline", async () => {
  for (const status of [
    () => answer(503, { detail: { code: "BACKEND_UNAVAILABLE" } }),
    () => answer(0, null, "TIMEOUT"),
  ]) {
    const { job } = orderedSaveJob([queued("q0")]);
    const { calls, post } = fakePost({
      "memory.extraction_status_mine": status,
      "memory.set_from_messages": () => answer(200, { written: [] }),
    });
    await runFlushJob(job, { post, cursor: memCursor() });
    assert.equal(calls.at(-1).body.defer, false);
  }
});

test("a save with nothing queued, or nothing pending, posts inline; an automatic window asks nothing", async () => {
  const post = (status) =>
    fakePost({
      "memory.extraction_status_mine": () => answer(200, { batches: [{ queue_id: "q0", status }] }),
      "memory.set_from_messages": () => answer(200, { written: [] }),
    });
  const none = post("pending");
  await runFlushJob(orderedSaveJob([]).job, { post: none.post, cursor: memCursor() });
  assert.deepEqual(
    none.calls.map((c) => [c.op, c.body.defer]),
    [["memory.set_from_messages", false]],
  );
  const done = post("done");
  await runFlushJob(orderedSaveJob([queued("q0")]).job, { post: done.post, cursor: memCursor() });
  assert.equal(done.calls.at(-1).body.defer, false);
  const automatic = orderedSaveJob([queued("q0")]).job;
  delete automatic.report;
  const auto = post("pending");
  await runFlushJob(automatic, { post: auto.post, cursor: memCursor() });
  assert.deepEqual(
    auto.calls.map((c) => c.op),
    ["memory.set_from_messages"],
  );
});
