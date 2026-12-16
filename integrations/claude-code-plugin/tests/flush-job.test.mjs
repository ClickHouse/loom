import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { assertMode } from "./host-env.mjs";
import { bodyOf, dispatchFlush, jobPath, outcomeOf, runFlushJob, spawnDetached } from "../lib/flush-job.mjs";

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

test("dispatchFlush writes the job and spawns the flusher detached with the request bound", () => {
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
