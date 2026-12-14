import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { assertMode } from "./host-env.mjs";
import { dispatchFlush, jobPath, runFlushJob, spawnDetached } from "../lib/flush-job.mjs";

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushjob-"));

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
  assert.deepEqual(await runFlushJob(job, { post: async () => ({ stored: true }), cursor: ok }), {
    postsOk: false,
    appendsOk: true,
  });
  assert.equal(ok.files["/c"], "99");
  const partial = memCursor({ "/c": "10" });
  let n = 0;
  await runFlushJob(job, { post: async () => (n++ ? null : { stored: true }), cursor: partial });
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
        resolve({ stored: true });
      }, arrival[body.msg_id]),
    );
  const job = { appends: [{ msg_id: "prompt" }, { msg_id: "reply" }], cursorPath: "/c", advanceTo: 9 };
  const cursor = memCursor({ "/c": "0" });
  assert.deepEqual(await runFlushJob(job, { post, cursor }), { postsOk: false, appendsOk: true });
  assert.deepEqual(stamped, ["prompt", "reply"]);
  assert.equal(cursor.files["/c"], "9");
});

test("the first failed append ends the batch, so a re-send never lands a later turn first", async () => {
  const sent = [];
  const post = async (_op, body) => (sent.push(body.msg_id), body.msg_id === "b" ? null : { stored: true });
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
      setTimeout(() => resolve({ stored: true }), 40);
    });
  const job = { appends: [{ msg_id: "a" }, { msg_id: "b" }], cursorPath: "/c", advanceTo: 9 };
  const cursor = memCursor({ "/c": "0" });
  const result = await runFlushJob(job, { post: slow, cursor, appendsStartBy: Date.now() + 20 });
  assert.equal(result.appendsOk, false);
  assert.deepEqual(sent, ["a"]);
  assert.equal(cursor.files["/c"], "0");
});

test("the replies reach the recording note", async () => {
  const seen = [];
  await runFlushJob(
    { appends: [{ org: "o", namespace: "n" }] },
    {
      post: async () => ({ stored: false, reason: "logging_disabled" }),
      cursor: memCursor(),
      noteRecording: (a, r) => seen.push([a, r]),
    },
  );
  assert.deepEqual(seen, [[[{ org: "o", namespace: "n" }], [{ stored: false, reason: "logging_disabled" }]]]);
});

test("a failed optimistic post rolls its cursor back unless a later job moved it", async () => {
  const job = {
    posts: [{ op: "session.brief_save", body: { a: 1 } }],
    cursorPath: "/b",
    advanceTo: 50,
    rollbackTo: 20,
  };
  const failed = memCursor({ "/b": "50" });
  assert.equal((await runFlushJob(job, { post: async () => null, cursor: failed })).postsOk, false);
  assert.equal(failed.files["/b"], "20");
  const movedOn = memCursor({ "/b": "80" });
  await runFlushJob(job, { post: async () => null, cursor: movedOn });
  assert.equal(movedOn.files["/b"], "80");
  const landed = memCursor({ "/b": "50" });
  assert.equal((await runFlushJob(job, { post: async () => ({ ok: true }), cursor: landed })).postsOk, true);
  assert.equal(landed.files["/b"], "50");
});

test("malformed jobs deliver nothing", async () => {
  const calls = [];
  const post = async (op) => (calls.push(op), {});
  await runFlushJob({ posts: [null, { op: 1, body: {} }, { op: "x" }], appends: "no" }, { post, cursor: memCursor() });
  await runFlushJob(null, { post, cursor: memCursor() });
  assert.deepEqual(calls, []);
});
