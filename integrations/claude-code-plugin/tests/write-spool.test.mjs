// The write spool (lib/write-spool.mjs): which failed writes wait, how its
// limits trim it, and how a replay settles each line by the server's answer.
// `post` stands in for the server; nothing here opens a socket.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { durablePath } from "../lib/durable-state.mjs";
import {
  MAX_AGE_MS,
  MAX_BYTES,
  MAX_EVENTS,
  SPOOLED_OPS,
  appendWrite,
  replayWrites,
  spoolBacklog,
  spoolable,
  sweepExpiredSpools,
  startReplay,
} from "../lib/write-spool.mjs";
import { claimFile, sweepStaleStateFiles, tmpStatePath, writePrivateFile } from "../lib/tmp-state.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

/** A JWT-shaped token whose one claim is `jti: "t"`, and one with `jti: "u"`. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";
const OTHER_TOKEN = "e30.eyJqdGkiOiJ1In0.sig";
const URL_ = "http://127.0.0.1:9";
const HOUR = 60 * 60 * 1000;
const SPOOL_RE = /^loom-write-spool-[0-9a-f]{12}\.writes\.jsonl$/;
const CLAIM_RE = /^loom-write-spool-claim-[0-9a-f]{12}\.writes\.jsonl$/;
const DROPS_RE = /^loom-write-spool-[0-9a-f]{12}\.drops\.json$/;

/** `fn({tmp})` in a fresh TMPDIR and HOME, with the hook's settings reset and
 *  `env` on top. */
async function inTmp(fn, env = {}) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-wspool-")));
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  const home = path.join(tmp, "home");
  fs.mkdirSync(home);
  try {
    const vars = { ...settings, HOME: home, TMPDIR: tmp, LOOM_BASE_URL: URL_, LOOM_API_KEY: TOKEN, ...env };
    return await withEnv(hostEnv(vars), () => fn({ tmp }));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

let n = 0;
/** A write as the transport hands it to appendWrite. */
const write = (fields = {}) => {
  n += 1;
  return {
    srv: URL_,
    tid: "t",
    op: "observe.record",
    key: `key-${n}`,
    session_id: "s1",
    headers: { "x-request-id": `r-${n}`, "x-loom-hook": "capture" },
    body: { text: `body ${n}` },
    ...fields,
  };
};
const spoolFile = (tmp, tid = "t") => tmpStatePath("write-spool", `${URL_}|${tid}`, { ext: ".writes.jsonl", tmp });
const named = (tmp, re) => fs.readdirSync(tmp).filter((f) => re.test(f));
/** The lines of the current spool, parsed. */
const lines = (tmp, tid = "t") => {
  try {
    return fs
      .readFileSync(spoolFile(tmp, tid), "utf8")
      .split("\n")
      .filter(Boolean)
      .map((l) => JSON.parse(l));
  } catch {
    return [];
  }
};
const keys = (tmp) => lines(tmp).map((l) => l.key);
/** Put `fields`-lines straight into the spool, as an earlier process left them. */
const seed = (tmp, items, tid = "t") =>
  writePrivateFile(
    spoolFile(tmp, tid),
    items
      .map(
        (f) =>
          `${JSON.stringify({ v: 1, ts_ms: Date.now(), srv: URL_, tid, op: "observe.record", session_id: "s1", headers: {}, body: {}, ...f })}\n`,
      )
      .join(""),
    { append: true },
  );
/** A stand-in for the transport: answers by `answer(key, call index)`, keeping each call. */
function server(answer = () => 200) {
  const calls = [];
  const post = async (op, body, opts) => {
    const key = opts.headers["Idempotency-Key"];
    const a = answer(key, calls.length);
    calls.push({ op, body, key, ...opts });
    return typeof a === "number" ? { status: a, body: a < 300 ? { ok: true } : null } : a;
  };
  return { calls, post };
}
const loomError = (status, code) => ({ status, body: { detail: { code, message: code } } });
const DOWN = { status: 0, body: null, error: "connect ECONNREFUSED", code: "ECONNREFUSED" };

test("only the two ops opt in", () => {
  assert.deepEqual([...SPOOLED_OPS].sort(), ["cost.record_turns", "observe.record"]);
});

test("spoolable: a network failure or a proxy's 5xx, never a send that was held or malformed", () => {
  const yes = [
    ...[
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
    ].map((code) => ({ status: 0, body: null, error: "x", code })),
    { status: 0, body: null, error: "socket hang up", code: "" },
    { status: 502, body: null },
    { status: 503, body: { message: "upstream down" } },
    { status: 504, body: null },
    // The server is up but its store is not: it says the write may be sent again.
    { status: 503, body: { detail: { code: "BACKEND_UNAVAILABLE", retryable: true } } },
    { status: 500, body: { detail: { code: "INTERNAL_ERROR", retryable: true } } },
  ];
  const no = [
    { status: 0, body: null, error: "off record", code: "OFF_RECORD" },
    { status: 0, body: null, code: "NO_TOKEN" },
    { status: 0, body: null, error: "x", code: "CLIENT_ERROR" },
    { status: 0, body: null, error: "x", code: "ERR_INVALID_URL" },
    { status: 0, body: null, error: "x", code: "ERR_INVALID_CHAR" },
    { status: 0, body: null, error: "x", code: "DEPTH_ZERO_SELF_SIGNED_CERT" },
    { status: 0, body: null, error: "x", code: "ERR_TLS_CERT_ALTNAME_INVALID" },
    { status: 0, body: null, code: "" },
    { status: 200, body: { ok: true } },
    { status: 400, body: null },
    { status: 404, body: null },
    { status: 429, body: null },
    { status: 500, body: null },
    loomError(503, "STORE_UNAVAILABLE"),
    loomError(503, "IDEMPOTENT_IN_PROGRESS"),
    loomError(502, "BAD"),
    { status: 503, body: { detail: { code: "BACKEND_UNAVAILABLE", retryable: false } } },
    { status: 409, body: { detail: { code: "ERASURE_RUNNING", retryable: true } } },
    { status: 429, body: { detail: { code: "RATE_LIMITED", retryable: true } } },
    undefined,
  ];
  for (const res of yes) assert.equal(spoolable(res), true, JSON.stringify(res));
  for (const res of no) assert.equal(spoolable(res), false, JSON.stringify(res));
});

test("appendWrite: a token with no jti, or a line with no key, gets no spool", () =>
  inTmp(({ tmp }) => {
    assert.equal(appendWrite(write({ tid: "" }), { tmp }), false);
    assert.equal(appendWrite(write({ tid: undefined }), { tmp }), false);
    assert.equal(appendWrite(write({ key: "" }), { tmp }), false);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("appendWrite: a 0600 spool of the named fields, with no bearer or cookie anywhere", () =>
  inTmp(({ tmp }) => {
    const w = write({
      headers: {
        authorization: `Bearer ${TOKEN}`,
        Authorization: `Bearer ${TOKEN}`,
        Cookie: "sid=1",
        "proxy-authorization": "x",
        "x-loom-hook": "capture",
      },
      extra: `Bearer ${TOKEN}`,
    });
    assert.equal(appendWrite(w, { tmp }), true);
    const files = fs.readdirSync(tmp).filter((f) => f !== "home");
    assert.equal(files.length, 1);
    assert.match(files[0], SPOOL_RE);
    if (process.platform !== "win32") assert.equal(fs.statSync(path.join(tmp, files[0])).mode & 0o777, 0o600);
    const text = fs.readFileSync(path.join(tmp, files[0]), "utf8");
    assert.ok(!text.includes(TOKEN) && !/authorization|cookie/i.test(text));
    const [line] = lines(tmp);
    assert.deepEqual(Object.keys(line).sort(), [
      "body",
      "headers",
      "key",
      "op",
      "session_id",
      "srv",
      "tid",
      "ts_ms",
      "v",
    ]);
    assert.deepEqual(line.headers, { "x-loom-hook": "capture" });
    assert.equal(line.key, w.key);
    assert.deepEqual(line.body, w.body);
  }));

test("appendWrite: a line that holds the current bearer is not written", () =>
  inTmp(({ tmp }) => {
    assert.equal(appendWrite(write({ body: { text: `leak ${TOKEN}` } }), { tmp, bearer: TOKEN }), false);
    assert.equal(appendWrite(write({ headers: { "x-note": TOKEN } }), { tmp, bearer: TOKEN }), false);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("appendWrite checks against the bearer it is given, never resolves a token, and never writes it", () =>
  inTmp(({ tmp }) => {
    // The token the request was sent with: a line holding it is refused though the environment holds another.
    assert.equal(
      withEnv({ LOOM_API_KEY: OTHER_TOKEN }, () => appendWrite(write({ body: { t: TOKEN } }), { tmp, bearer: TOKEN })),
      false,
    );
    // No token is looked up: an environment that holds none still appends.
    assert.equal(
      withEnv({ LOOM_API_KEY: "" }, () => appendWrite(write(), { tmp, bearer: TOKEN })),
      true,
    );
    assert.ok(!fs.readFileSync(spoolFile(tmp), "utf8").includes(TOKEN));
  }));

test("a spool over 2,000 lines keeps the newest and counts what it evicted", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(
      tmp,
      Array.from({ length: MAX_EVENTS }, (_, i) => ({ key: `old-${i}`, ts_ms: now - 10_000 + i })),
    );
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    const got = keys(tmp);
    // Trimmed to 90% of the cap, so the next 200 appends rewrite nothing.
    assert.equal(got.length, 1800);
    assert.equal(got[0], "old-201");
    assert.equal(got.at(-1), "new");
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 201);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    const before = fs.readFileSync(spoolFile(tmp), "utf8");
    for (let i = 0; i < 100; i += 1) appendWrite(write({ key: `more-${i}`, ts_ms: now }), { tmp, now });
    assert.equal(keys(tmp).length, 1900);
    assert.ok(fs.readFileSync(spoolFile(tmp), "utf8").startsWith(before), "no rewrite while under the cap");
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 201);
  }));

test("appending to a spool under its caps does not parse it", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const parses = [];
    const real = JSON.parse;
    seed(
      tmp,
      Array.from({ length: 1800 }, (_, i) => ({ key: `old-${i}`, ts_ms: now - 10_000 + i })),
    );
    const t0 = performance.now();
    JSON.parse = (...a) => (parses.push(1), real(...a));
    try {
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    } finally {
      JSON.parse = real;
    }
    const ms = performance.now() - t0;
    console.log(`append to a 1,800-line spool: ${ms.toFixed(2)} ms, ${parses.length} JSON.parse calls`);
    assert.ok(parses.length <= 1, "only the line being added is parsed, never the spool");
    assert.ok(ms < 500, `${ms} ms`);
    assert.equal(keys(tmp).length, 1801);
  }));

test("a spool over 8 MiB drops its oldest lines; one line over 8 MiB is dropped", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const big = "x".repeat(1024 * 1024);
    for (let i = 0; i < 9; i += 1) appendWrite(write({ key: `big-${i}`, body: { big }, ts_ms: now + i }), { tmp, now });
    const b = spoolBacklog({ tmp, now });
    assert.ok(b.bytes <= MAX_BYTES, `${b.bytes} bytes`);
    assert.equal(b.events + b.drops.evicted, 9);
    assert.ok(b.drops.evicted >= 1);
    assert.equal(keys(tmp).at(-1), "big-8");
    assert.ok(!keys(tmp).includes("big-0"));
    const before = b.drops.evicted;
    assert.equal(appendWrite(write({ body: { huge: "y".repeat(MAX_BYTES) } }), { tmp, now }), false);
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, before + 1);
    assert.equal(spoolBacklog({ tmp, now }).events, b.events);
  }));

test("a line older than 24 h is not counted as waiting, and a trim drops it as expired", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "stale", ts_ms: now - 25 * HOUR },
      { key: "fresh", ts_ms: now - HOUR },
    ]);
    appendWrite(write({ key: "new", ts_ms: now }), { tmp, now });
    assert.equal(spoolBacklog({ tmp, now }).events, 2);
    // Over the cap, a trim parses the spool anyway and drops what is past a day.
    seed(
      tmp,
      Array.from({ length: MAX_EVENTS }, (_, i) => ({ key: `b-${i}`, ts_ms: now - 5000 + i })),
    );
    appendWrite(write({ key: "last", ts_ms: now }), { tmp, now });
    assert.ok(!keys(tmp).includes("stale"));
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
  }));

test("sweepExpiredSpools removes a spool of another token or server a day old, and counts its lines", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    // Lines are expired by their own ts_ms, not by the age of the file.
    seed(tmp, [{ key: "mine", ts_ms: now - HOUR }]);
    seed(
      tmp,
      [
        { key: "theirs-1", ts_ms: now - 25 * HOUR },
        { key: "theirs-2", ts_ms: now - 26 * HOUR },
      ],
      "u",
    );
    appendWrite(write({ srv: "http://other.example", key: "elsewhere", ts_ms: now }), { tmp, now });
    const other = tmpStatePath("write-spool", `${URL_}|u`, { ext: ".writes.jsonl", tmp });
    const old = new Date(now - 25 * HOUR);
    fs.utimesSync(other, old, old);
    assert.equal(sweepExpiredSpools({ tmp, now }), 1);
    assert.ok(!fs.existsSync(other));
    assert.equal(keys(tmp).length, 1, "a fresh spool stays");
    assert.equal(named(tmp, SPOOL_RE).length, 2);
    // Counted under the identity of the lines, and shown by the backlog.
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 2);
    // A claim a dead replayer left is swept the same way once it is stale (its ctime is the
    // rename's, so the clock moves, not the file), and a second sweep finds nothing.
    const claim = claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    fs.utimesSync(claim, old, old);
    const later = now + 11 * 60 * 1000;
    assert.equal(sweepExpiredSpools({ tmp, now: later }), 1);
    assert.equal(sweepExpiredSpools({ tmp, now: later }), 0);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 2);
  }));

test("sweepExpiredSpools keeps a line appended while it counts the expired ones, and a fresh line of an old file", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const old = new Date(now - 25 * HOUR);
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
    fs.utimesSync(spoolFile(tmp), old, old);
    // A writer appends as the sweep records its drop count.
    const real = fs.writeSync;
    let armed = true;
    t.mock.method(fs, "writeSync", (...args) => {
      if (armed) {
        armed = false;
        assert.equal(appendWrite(write({ key: "fresh", ts_ms: now }), { tmp, now }), true);
      }
      return real(...args);
    });
    assert.equal(sweepExpiredSpools({ tmp, now }), 1);
    assert.deepEqual(keys(tmp), ["fresh"]);
    assert.equal(spoolBacklog({ tmp, now }).events, 1);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    // A fresh line in an old file (one appended after its age was read) stays too.
    seed(
      tmp,
      [
        { key: "stale-2", ts_ms: now - 25 * HOUR },
        { key: "fresh-2", ts_ms: now - HOUR },
      ],
      "u",
    );
    fs.utimesSync(spoolFile(tmp, "u"), old, old);
    assert.equal(sweepExpiredSpools({ tmp, now }), 1);
    assert.deepEqual(
      lines(tmp, "u").map((l) => l.key),
      ["fresh-2"],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 2);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("a replay that claims the spool between a writer's open and its write does not lose the line", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const a = write({ ts_ms: now - 2000 });
    const b = write({ ts_ms: now - 1000 });
    assert.equal(appendWrite(a, { tmp, now }), true);
    const s = server();
    const real = fs.writeSync;
    let replay;
    // The replay claims and reads the spool (A only) as B's write is about to land in it.
    t.mock.method(fs, "writeSync", (...args) => {
      if (!replay) replay = replayWrites({ tmp, now, post: s.post, isOff: () => false });
      return real(...args);
    });
    assert.equal(appendWrite(b, { tmp, now }), true);
    const out = await replay;
    assert.deepEqual(
      s.calls.map((c) => c.key),
      [a.key],
    );
    assert.equal(out.sent, 1);
    // B's line is back in the spool under its own key, for the next replay.
    assert.deepEqual(keys(tmp), [b.key]);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    const next = server();
    t.mock.restoreAll();
    assert.equal((await replayWrites({ tmp, now, post: next.post, isOff: () => false })).sent, 1);
    assert.deepEqual(
      next.calls.map((c) => c.key),
      [b.key],
    );
  }));

test("spoolBacklog counts waiting lines, their oldest and the drops, over every identity", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    assert.deepEqual(spoolBacklog({ tmp, now }), {
      events: 0,
      bytes: 0,
      oldestMs: 0,
      drops: { evicted: 0, expired: 0, refused: 0, conflict: 0, off_record: 0 },
    });
    appendWrite(write({ ts_ms: now - 3000 }), { tmp, now });
    appendWrite(write({ tid: "u", ts_ms: now - 5000 }), { tmp, now });
    const b = spoolBacklog({ tmp, now });
    assert.equal(b.events, 2);
    assert.equal(b.oldestMs, now - 5000);
    assert.ok(b.bytes > 0);
    assert.equal(named(tmp, DROPS_RE).length, 0);
  }));

test("the day-old state sweep leaves a spool, a claim and the drop counts alone", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ ts_ms: now }), { tmp, now });
    appendWrite(write({ tid: "u", ts_ms: now }), { tmp, now });
    claimFile(spoolFile(tmp, "u"), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    appendWrite(write({ body: { huge: "y".repeat(MAX_BYTES) } }), { tmp, now }); // a drop count file
    const files = fs.readdirSync(tmp).filter((f) => f !== "home");
    assert.equal(named(tmp, SPOOL_RE).length + named(tmp, CLAIM_RE).length + named(tmp, DROPS_RE).length, files.length);
    assert.equal(files.length, 3);
    const old = new Date(now - 3 * 24 * HOUR);
    for (const f of files) fs.utimesSync(path.join(tmp, f), old, old);
    assert.equal(sweepStaleStateFiles({ tmp, now }), 0);
    assert.deepEqual(
      fs
        .readdirSync(tmp)
        .filter((f) => f !== "home")
        .sort(),
      files.sort(),
    );
  }));

test("replay posts oldest first, each with its headers and Idempotency-Key, and empties the spool", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [write({ ts_ms: now - 3000 }), write({ ts_ms: now - 2000 }), write({ ts_ms: now - 1000 })];
    for (const w of [ws[2], ws[0], ws[1]]) appendWrite(w, { tmp, now });
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ws.map((w) => w.key),
    );
    assert.deepEqual(s.calls[0].body, ws[0].body);
    assert.equal(s.calls[0].op, "observe.record");
    assert.equal(s.calls[0].headers["x-request-id"], ws[0].headers["x-request-id"]);
    assert.equal(s.calls[0].headers["Idempotency-Key"], ws[0].key);
    assert.equal(s.calls[0].token, TOKEN);
    assert.equal(out.sent, 3);
    assert.equal(out.kept, 0);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("replay stops at the first line the server cannot take and keeps the rest in order", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1, 2, 3].map((i) => write({ ts_ms: now - 4000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server((_k, i) => (i === 1 ? DOWN : 200));
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 2);
    assert.deepEqual(keys(tmp), [ws[1].key, ws[2].key, ws[3].key]);
    assert.equal(out.sent, 1);
    assert.equal(out.kept, 3);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    // The same line, the same key, once the server is back.
    const again = server();
    await replayWrites({ tmp, now, post: again.post, isOff: () => false });
    assert.deepEqual(
      again.calls.map((c) => c.key),
      [ws[1].key, ws[2].key, ws[3].key],
    );
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("replay: a server that committed the write but never answered is posted again with the same key", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const w = write({ ts_ms: now });
    appendWrite(w, { tmp, now });
    const committed = new Map();
    // First send: stored, answer lost. Replay: the stand-in answers from its record.
    committed.set(w.key, "row-1");
    const post = async (_op, _body, { headers }) => ({
      status: 200,
      body: { stored: committed.has(headers["Idempotency-Key"]), replay: true },
    });
    const out = await replayWrites({ tmp, now, post, isOff: () => false });
    assert.equal(out.sent, 1);
    assert.equal(committed.size, 1);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("replay: a 409 IDEMPOTENT_CONFLICT is dropped and counted, and the pass goes on", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1].map((i) => write({ ts_ms: now - 2000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server((_k, i) => (i === 0 ? loomError(409, "IDEMPOTENT_CONFLICT") : 200));
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 2);
    assert.equal(out.conflict, 1);
    assert.equal(out.sent, 1);
    assert.deepEqual(
      fs.readdirSync(tmp).filter((f) => !SPOOL_RE.test(f) && f !== "home" && !DROPS_RE.test(f)),
      [],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.conflict, 1);
    assert.equal(spoolBacklog({ tmp, now }).events, 0);
  }));

test("replay: a 503 IDEMPOTENT_IN_PROGRESS keeps the line and stops", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1].map((i) => write({ ts_ms: now - 2000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server(() => loomError(503, "IDEMPOTENT_IN_PROGRESS"));
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 1);
    assert.deepEqual(
      keys(tmp),
      ws.map((w) => w.key),
    );
    assert.equal(out.kept, 2);
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 0);
  }));

test("replay: what the server refuses is dropped, what it may accept later is kept", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const answers = [
      [{ status: 422, body: { detail: [{ msg: "bad" }] } }, "refused"],
      [{ status: 400, body: null }, "refused"],
      [{ status: 500, body: { detail: { code: "INTERNAL_ERROR", retryable: false } } }, "refused"],
      [{ status: 403, body: null }, "refused"],
      [{ status: 404, body: null }, "refused"],
      [{ status: 500, body: { detail: "internal error" } }, "keep"],
      [{ status: 500, body: null }, "keep"],
      [{ status: 503, body: { detail: { code: "BACKEND_UNAVAILABLE", retryable: true } } }, "keep"],
      [{ status: 503, body: { detail: { code: "IDEMPOTENT_TAKEN_OVER", retryable: true } } }, "keep"],
      [{ status: 503, body: { detail: { code: "GRANT_BUSY", retryable: true } } }, "keep"],
      [{ status: 409, body: { detail: { code: "ERASURE_RUNNING", retryable: true } } }, "keep"],
      [
        {
          status: 409,
          body: { detail: { code: "SESSION_PROTECTION_REQUIRED", category: "configuration", retryable: false } },
        },
        "keep",
      ],
      [
        { status: 503, body: { detail: { code: "SCHEMA_PENDING", category: "configuration", retryable: false } } },
        "keep",
      ],
      [{ status: 400, body: { detail: { code: "VALIDATION", category: "input", retryable: false } } }, "refused"],
      [{ status: 409, body: { detail: { code: "DIRECTORY_RECONCILING", retryable: true } } }, "keep"],
      [{ status: 503, body: { detail: { code: "BACKEND_UNAVAILABLE" } } }, "keep"],
      [{ status: 401, body: null }, "keep"],
      [{ status: 429, body: null }, "keep"],
      [{ status: 500, body: null }, "keep"],
      [{ status: 302, body: null }, "keep"],
      [{ status: 502, body: null }, "keep"],
      [{ status: 0, body: null, code: "OFF_RECORD", error: "off record" }, "keep"],
      [{ status: 0, body: null, code: "NO_TOKEN" }, "keep"],
    ];
    for (const [res, want] of answers) {
      const w = write({ ts_ms: now });
      appendWrite(w, { tmp, now });
      const out = await replayWrites({ tmp, now, post: server(() => res).post, isOff: () => false });
      assert.equal(out.refused, want === "refused" ? 1 : 0, JSON.stringify(res));
      assert.deepEqual(keys(tmp), want === "keep" ? [w.key] : [], JSON.stringify(res));
      fs.rmSync(spoolFile(tmp), { force: true });
    }
  }));

test("replay keeps another token's line and posts only this one's", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "theirs", tid: "u", ts_ms: now - 2000 },
      { key: "mine", ts_ms: now - 1000 },
      { key: "other-server", srv: "http://other.example", ts_ms: now - 500 },
    ]);
    const s = server();
    await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["mine"],
    );
    // Back in their own spools, whose names hold the identity.
    const left = fs.readdirSync(tmp).filter((f) => SPOOL_RE.test(f));
    assert.equal(left.length, 2);
    assert.equal(spoolBacklog({ tmp, now }).events, 2);
  }));

test("a replay under another token leaves the spool alone and posts nothing", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ ts_ms: now }), { tmp, now });
    const before = fs.readFileSync(spoolFile(tmp), "utf8");
    const s = server();
    await withEnv({ LOOM_API_KEY: OTHER_TOKEN }, () => replayWrites({ tmp, now, post: s.post, isOff: () => false }));
    assert.equal(s.calls.length, 0);
    assert.equal(fs.readFileSync(spoolFile(tmp), "utf8"), before);
    // A token with no jti has no spool at all.
    await withEnv({ LOOM_API_KEY: "opaque-token" }, () => replayWrites({ tmp, now, post: s.post, isOff: () => false }));
    assert.equal(s.calls.length, 0);
    assert.equal(fs.readFileSync(spoolFile(tmp), "utf8"), before);
  }));

test("replay drops a line of a session that is off the record, and counts it", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ key: "off", session_id: "off-1", ts_ms: now - 2000 }), { tmp, now });
    appendWrite(write({ key: "on", session_id: "on-1", ts_ms: now - 1000 }), { tmp, now });
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: (id) => id === "off-1" });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["on"],
    );
    assert.equal(out.off_record, 1);
    assert.equal(spoolBacklog({ tmp, now }).drops.off_record, 1);
  }));

test("replay asks again before each post: a session switched off during the pass stops its later lines", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ key: "first", session_id: "s-1", ts_ms: now - 2000 }), { tmp, now });
    appendWrite(write({ key: "second", session_id: "s-1", ts_ms: now - 1000 }), { tmp, now });
    let answered = false;
    const s = server();
    const post = async (...args) => {
      const res = await s.post(...args);
      answered = true;
      return res;
    };
    const out = await replayWrites({ tmp, now, post, isOff: () => answered });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["first"],
    );
    assert.equal(out.sent, 1);
    assert.equal(out.off_record, 1);
    assert.equal(out.kept, 0);
    assert.deepEqual(lines(tmp), []);
  }));

test("replay reads the session record itself, and an unreadable one or no session reads as off", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const bad = durablePath("sessions", "bad-1");
    fs.mkdirSync(path.dirname(bad), { recursive: true });
    fs.writeFileSync(bad, "{ not json");
    appendWrite(write({ key: "unreadable", session_id: "bad-1", ts_ms: now - 3000 }), { tmp, now });
    appendWrite(write({ key: "nosession", session_id: "", ts_ms: now - 2000 }), { tmp, now });
    appendWrite(write({ key: "fine", session_id: "never-seen", ts_ms: now - 1000 }), { tmp, now });
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["fine"],
    );
    assert.equal(out.off_record, 2);
  }));

test("replay drops a line older than 24 h and counts it", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "stale", ts_ms: now - 25 * HOUR },
      { key: "fresh", ts_ms: now - 1000 },
    ]);
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["fresh"],
    );
    assert.equal(out.expired, 1);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    assert.equal(MAX_AGE_MS, 24 * HOUR);
  }));

test("a second replayer, started while the first runs, claims nothing and posts nothing", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1, 2].map((i) => write({ ts_ms: now - 3000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server();
    const [a, b] = await Promise.all([
      replayWrites({ tmp, now, post: s.post, isOff: () => false }),
      replayWrites({ tmp, now, post: s.post, isOff: () => false }),
    ]);
    assert.equal(s.calls.length, 3);
    assert.equal(a.sent + b.sent, 3);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("a claim a dead process left is taken over once stale, and not before", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ key: "left", ts_ms: now - 1000 }), { tmp, now });
    claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    assert.equal(named(tmp, CLAIM_RE).length, 1);
    const s = server();
    await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 0);
    assert.equal(named(tmp, CLAIM_RE).length, 1);
    assert.equal(spoolBacklog({ tmp, now }).events, 1);
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["left"],
    );
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("a replay past its deadline, or whose post throws, keeps every line", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1].map((i) => write({ ts_ms: now - 2000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server();
    const late = await replayWrites({ tmp, now, post: s.post, deadlineMs: 0, isOff: () => false });
    assert.equal(s.calls.length, 0);
    assert.equal(late.kept, 2);
    const boom = await replayWrites({
      tmp,
      now,
      post: async () => {
        throw new Error("boom");
      },
      isOff: () => false,
    });
    assert.equal(boom.kept, 2);
    assert.deepEqual(
      keys(tmp),
      ws.map((w) => w.key),
    );
  }));

test("the bound of a replayed post is the request bound, or what is left of the deadline", () =>
  inTmp(
    async ({ tmp }) => {
      const now = Date.now();
      appendWrite(write({ ts_ms: now }), { tmp, now });
      const s = server();
      await replayWrites({ tmp, now, post: s.post, deadlineMs: 5000, isOff: () => false });
      assert.ok(s.calls[0].timeoutMs > 0 && s.calls[0].timeoutMs <= 1234, String(s.calls[0].timeoutMs));
    },
    { LOOM_HOOK_TIMEOUT_MS: "1234" },
  ));

test("replay leaves a line whose op the caller does not allow, and goes on with the rest", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [
      write({ op: "observe.record", ts_ms: now - 3000 }),
      write({ op: "cost.record_turns", ts_ms: now - 2000 }),
      write({ op: "observe.record", ts_ms: now - 1000 }),
    ];
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server();
    const out = await replayWrites({
      tmp,
      now,
      post: s.post,
      isOff: () => false,
      allowed: (op) => op === "cost.record_turns",
    });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      [ws[1].key],
    );
    assert.equal(out.sent, 1);
    assert.equal(out.kept, 2);
    assert.deepEqual(keys(tmp), [ws[0].key, ws[2].key]);
  }));

test("replay never sends an op that does not opt in, whatever a spool file holds", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "planted", op: "memory.delete", ts_ms: now - 2000 },
      { key: "mine", ts_ms: now - 1000 },
    ]);
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["mine"],
    );
    assert.equal(out.refused, 1);
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 1);
  }));

test("replay keeps a line the server answers with a retryable 5xx while its store is down", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1, 2].map((i) => write({ ts_ms: now - 3000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server(() => ({ status: 503, body: { detail: { code: "BACKEND_UNAVAILABLE", retryable: true } } }));
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 1);
    assert.equal(out.refused, 0);
    assert.equal(out.kept, 3);
    assert.deepEqual(
      keys(tmp),
      ws.map((w) => w.key),
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 0);
  }));

test("replay keeps every line, in order, when the server refuses them for its own configuration", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1, 2].map((i) => write({ ts_ms: now - 3000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const refusal = {
      status: 409,
      body: { detail: { code: "SESSION_PROTECTION_REQUIRED", category: "configuration", retryable: false } },
    };
    const s = server(() => refusal);
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 1);
    assert.equal(out.refused, 0);
    assert.equal(out.kept, 3);
    assert.deepEqual(
      keys(tmp),
      ws.map((w) => w.key),
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 0);
  }));

test("a line a day old leaves the file at the next append, though the spool is within its caps", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "stale", ts_ms: now - 25 * HOUR },
      { key: "fresh", ts_ms: now - HOUR },
    ]);
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    assert.deepEqual(keys(tmp), ["fresh", "new"]);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    // A first line under a day old costs no rewrite.
    const before = fs.readFileSync(spoolFile(tmp), "utf8");
    appendWrite(write({ key: "again", ts_ms: now }), { tmp, now });
    assert.ok(fs.readFileSync(spoolFile(tmp), "utf8").startsWith(before));
  }));

test("a day-old first line in a nearly full spool expires alone: no fresh line is evicted", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const lines = [{ key: "stale", ts_ms: now - 25 * HOUR }];
    for (let i = 0; i < 1948; i += 1) lines.push({ key: `k${i}`, ts_ms: now - HOUR + i });
    seed(tmp, lines);
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    const left = keys(tmp);
    assert.equal(left.length, 1949);
    assert.equal(left.includes("stale"), false);
    const drops = spoolBacklog({ tmp, now }).drops;
    assert.equal(drops.expired, 1);
    assert.equal(drops.evicted || 0, 0);
  }));

test("a spool whose first line is not a spool line, or empty, is not taken for a day old", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    fs.writeFileSync(spoolFile(tmp), "not json at all\n", { mode: 0o600 });
    assert.equal(appendWrite(write({ key: "a", ts_ms: now }), { tmp, now }), true);
    // No rewrite: the foreign line stays, the new one follows it, nothing counts as expired.
    const raw = fs.readFileSync(spoolFile(tmp), "utf8").split("\n").filter(Boolean);
    assert.equal(raw[0], "not json at all");
    assert.equal(JSON.parse(raw[1]).key, "a");
    assert.equal(spoolBacklog({ tmp, now }).drops.expired || 0, 0);
    fs.writeFileSync(spoolFile(tmp), "", { mode: 0o600 });
    assert.equal(appendWrite(write({ key: "b", ts_ms: now }), { tmp, now }), true);
    assert.deepEqual(keys(tmp), ["b"]);
  }));

test("a replayer that exits before its pass ends puts the lines back and leaves no claim", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "one", ts_ms: now - 2000 },
      { key: "two", ts_ms: now - 1000 },
    ]);
    // A post that never answers, and a process that exits under it, as the replayer's exit timer does.
    const lib = new URL("../lib/write-spool.mjs", import.meta.url).href;
    const script = `import { replayWrites } from ${JSON.stringify(lib)};
      setTimeout(() => process.exit(0), 300);
      await replayWrites({ post: () => (console.log("posting"), new Promise(() => {})), isOff: () => false });`;
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: process.env.HOME,
        TMPDIR: tmp,
        LOOM_BASE_URL: URL_,
        LOOM_API_KEY: TOKEN,
      }),
      encoding: "utf8",
      timeout: 20_000,
    });
    assert.equal(r.status, 0, r.stderr);
    assert.ok(r.stdout.includes("posting"), "the replay reached its first post before the exit");
    assert.deepEqual(keys(tmp), ["one", "two"]);
    assert.equal(fs.readdirSync(tmp).filter((f) => f.startsWith("loom-write-spool-claim-")).length, 0);
  }));

test("replay drops a 403 or 404 line and goes on with the next one", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1, 2].map((i) => write({ ts_ms: now - 3000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    const s = server((_k, i) => [403, 404, 200][i]);
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 3);
    assert.equal(out.refused, 2);
    assert.equal(out.sent, 1);
    assert.deepEqual(
      fs.readdirSync(tmp).filter((f) => SPOOL_RE.test(f)),
      [],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 2);
  }));

test("replay expires a line a minute before the server's record of its key does", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(
      tmp,
      [
        { key: "nearly", ts_ms: now - MAX_AGE_MS + 30_000 },
        { key: "past", ts_ms: now - MAX_AGE_MS + 90_000 },
      ].reverse(),
    );
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["past"],
    );
    assert.equal(out.expired, 1);
  }));

test("startReplay: a claim a dead replayer left starts one only when asked for orphans", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    appendWrite(write({ ts_ms: now }), { tmp, now });
    const claim = claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    const starts = [];
    const spawn = (...a) => (starts.push(a), true);
    assert.equal(startReplay({ tmp, now, spawn }), false, "no spool of its own");
    assert.equal(startReplay({ tmp, now, spawn, orphans: true }), false, "a claim still being replayed");
    // ctime is the rename's: move the clock instead of the file.
    assert.equal(startReplay({ tmp, now: now + 11 * 60 * 1000, spawn, orphans: true }), true);
    assert.equal(starts.length, 1);
    assert.ok(fs.existsSync(claim));
  }));

test("a replay that claims the spool between a trim's stat and its read leaves the appended line in the claim", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    // A day-old first line sends the trim to read the spool's first bytes.
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
    const spool = spoolFile(tmp);
    const real = fs.openSync;
    let armed = true;
    t.mock.method(fs, "openSync", (...args) => {
      if (armed && args[0] === spool && args[1] === "r") {
        armed = false;
        claimFile(spool, { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
      }
      return real(...args);
    });
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    assert.equal(armed, false, "the claim happened between the stat and the read");
    const [claim] = named(tmp, CLAIM_RE);
    assert.deepEqual(
      fs
        .readFileSync(path.join(tmp, claim), "utf8")
        .split("\n")
        .filter(Boolean)
        .map((l) => JSON.parse(l).key),
      ["stale", "new"],
    );
    assert.deepEqual(named(tmp, SPOOL_RE), []);
  }));

test("a replay that cannot put its lines back leaves its claim, and the next one takes it over", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [{ key: "kept", ts_ms: now - 1000 }]);
    const spool = spoolFile(tmp);
    const planted = path.join(tmp, "planted");
    // The spool's path becomes a hard link, which writePrivateFile refuses.
    const post = async () => {
      fs.writeFileSync(planted, "");
      fs.linkSync(planted, spool);
      return DOWN;
    };
    const out = await replayWrites({ tmp, now, post, isOff: () => false });
    assert.equal(out.kept, 1);
    const [claim] = named(tmp, CLAIM_RE);
    assert.ok(claim, "the claim stays");
    assert.match(fs.readFileSync(path.join(tmp, claim), "utf8"), /"key":"kept"/);
    fs.unlinkSync(spool);
    const s = server();
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["kept"],
    );
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("sweepExpiredSpools removes drop counts a day old, by ts or by mtime, and keeps the ones it writes", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const huge = (tid, at) => appendWrite(write({ tid, body: { huge: "y".repeat(MAX_BYTES) } }), { tmp, now: at });
    const dropsOf = (tid) => tmpStatePath("write-spool", `${URL_}|${tid}`, { ext: ".drops.json", tmp });
    huge("old", now - 25 * HOUR);
    huge("new", now);
    const noTs = dropsOf("nots");
    fs.writeFileSync(noTs, "{not json");
    const aged = new Date(now - 25 * HOUR);
    fs.utimesSync(noTs, aged, aged);
    const fresh = dropsOf("fresh-mtime");
    fs.writeFileSync(fresh, "{not json");
    // An expired spool whose sweep writes a drop count of its own, with ts = now.
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }], "w");
    fs.utimesSync(spoolFile(tmp, "w"), aged, aged);
    sweepExpiredSpools({ tmp, now });
    assert.ok(!fs.existsSync(dropsOf("old")), "a count whose ts is a day old");
    assert.ok(!fs.existsSync(noTs), "a count with no ts and a day-old mtime");
    assert.ok(fs.existsSync(fresh), "a count with no ts and a fresh mtime");
    assert.ok(fs.existsSync(dropsOf("new")));
    assert.ok(fs.existsSync(dropsOf("w")), "the count the sweep just wrote");
    // spoolBacklog only reads: the old file it ignores stays until a sweep.
    huge("old2", now - 25 * HOUR);
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 1);
    assert.ok(fs.existsSync(dropsOf("old2")));
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
  }));

test("a drop count is renamed into place from a temporary file, which never stays", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const renames = [];
    const real = fs.renameSync;
    t.mock.method(fs, "renameSync", (from, to) => {
      renames.push([path.basename(from), path.basename(to)]);
      return real(from, to);
    });
    for (let i = 0; i < 3; i += 1) appendWrite(write({ body: { huge: "y".repeat(MAX_BYTES) } }), { tmp, now });
    const [drops] = named(tmp, DROPS_RE);
    assert.equal(renames.length, 3);
    for (const [from, to] of renames) {
      assert.equal(to, drops);
      assert.match(from, /\.tmp$/);
    }
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 3);
    assert.deepEqual(fs.readdirSync(tmp).sort(), ["home", drops]);
    assert.equal(fs.statSync(path.join(tmp, drops)).mode & 0o777, 0o600);
  }));

const RETRY = { status: 503, body: { detail: { code: "STORE_DOWN", message: "down", retryable: true } } };
/** The text of the one claim in `tmp`. */
const claimText = (tmp) => {
  const claims = named(tmp, CLAIM_RE);
  assert.equal(claims.length, 1, "one claim stays");
  return fs.readFileSync(path.join(tmp, claims[0]), "utf8");
};
const claimKeys = (tmp) =>
  claimText(tmp)
    .split("\n")
    .filter(Boolean)
    .map((l) => JSON.parse(l).key);

test("a replay whose put-back fails with ENOSPC keeps its claim with every line, and the next one posts them", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "one", ts_ms: now - 2000 },
      { key: "two", ts_ms: now - 1000 },
    ]);
    t.mock.method(
      fs,
      "writeSync",
      () => {
        throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
      },
      { times: 1 },
    );
    const out = await replayWrites({ tmp, now, post: server(() => RETRY).post, isOff: () => false });
    assert.equal(out.sent, 0);
    assert.deepEqual(claimKeys(tmp), ["one", "two"]);
    assert.deepEqual(keys(tmp), [], "the failed write left no line");
    const s = server();
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["one", "two"],
    );
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("a replay whose put-back writes a short count writes every line whole, and the next one posts them", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "one", ts_ms: now - 2000 },
      { key: "two", ts_ms: now - 1000 },
    ]);
    const real = fs.writeSync;
    // The first write takes half its bytes, as a nearly full disk does.
    t.mock.method(
      fs,
      "writeSync",
      (fd, data) => {
        const buf = Buffer.from(data);
        return real(fd, buf, 0, Math.floor(buf.length / 2));
      },
      { times: 1 },
    );
    await replayWrites({ tmp, now, post: server(() => RETRY).post, isOff: () => false });
    t.mock.restoreAll();
    assert.deepEqual(keys(tmp), ["one", "two"]);
    assert.equal(fs.readFileSync(spoolFile(tmp), "utf8").split("\n").length, 3, "two whole lines, no half line");
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    const s = server();
    await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["one", "two"],
    );
  }));

/** Make the next read of a file by descriptor, which is how every spool read goes, fail with EIO. */
const failNextRead = (t) =>
  t.mock.method(
    fs,
    "readFileSync",
    () => {
      throw Object.assign(new Error("input/output error"), { code: "EIO" });
    },
    { times: 1 },
  );

test("a replay that cannot read its claim, or a stale one, leaves it for the next pass", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [{ key: "kept", ts_ms: now - 1000 }]);
    failNextRead(t);
    const s = server();
    await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 0);
    assert.deepEqual(claimKeys(tmp), ["kept"]);
    // A stale claim that cannot be read is taken over again, not dropped.
    failNextRead(t);
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 0);
    assert.deepEqual(claimKeys(tmp), ["kept"]);
    await replayWrites({ tmp, now: now + 22 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["kept"],
    );
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

test("a trim that cannot read its claim leaves it with its lines for a later pass", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
    failNextRead(t);
    // The day-old first line sends the append to trim, which claims the spool and reads it.
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    assert.deepEqual(claimKeys(tmp), ["stale", "new"]);
    assert.deepEqual(named(tmp, SPOOL_RE), []);
    const s = server();
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["new"],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("a sweep that cannot read its claim leaves it, and the next sweep counts and keeps its lines", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const old = new Date(now - 25 * HOUR);
    seed(
      tmp,
      [
        { key: "stale", ts_ms: now - 25 * HOUR },
        { key: "fresh", ts_ms: now - HOUR },
      ],
      "u",
    );
    fs.utimesSync(spoolFile(tmp, "u"), old, old);
    failNextRead(t);
    assert.equal(sweepExpiredSpools({ tmp, now }), 0);
    assert.deepEqual(claimKeys(tmp), ["stale", "fresh"]);
    // The claim's ctime is the rename's: the next sweep is once it is stale.
    assert.equal(sweepExpiredSpools({ tmp, now: now + 11 * 60 * 1000 }), 1);
    assert.deepEqual(
      lines(tmp, "u").map((l) => l.key),
      ["fresh"],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("sweepExpiredSpools expires a day-old line in a spool written today, and keeps its fresh one", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    // Another token's spool: the sweep is the only thing that ends its lines.
    seed(
      tmp,
      [
        { key: "old", ts_ms: now - 25 * HOUR },
        { key: "recent", ts_ms: now - 10 * HOUR },
      ],
      "u",
    );
    seed(tmp, [{ key: "fresh", ts_ms: now - HOUR }], "v");
    const before = fs.statSync(spoolFile(tmp, "v")).ino;
    assert.equal(sweepExpiredSpools({ tmp, now }), 1);
    assert.deepEqual(
      lines(tmp, "u").map((l) => l.key),
      ["recent"],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    assert.equal(fs.statSync(spoolFile(tmp, "v")).ino, before, "a spool of fresh lines is not taken");
  }));

test("an append after a failed one that left a fragment starts a new line, and a replay posts it", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const real = fs.writeSync;
    let calls = 0;
    // The first write takes half its bytes, and the next one fails, as a disk that fills does.
    t.mock.method(fs, "writeSync", (fd, data, ...rest) => {
      calls += 1;
      if (calls === 1) {
        const buf = Buffer.from(data);
        return real(fd, buf, 0, Math.floor(buf.length / 2));
      }
      throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
    });
    assert.equal(appendWrite(write({ key: "torn", ts_ms: now - 2000 }), { tmp, now }), false);
    t.mock.restoreAll();
    assert.ok(!fs.readFileSync(spoolFile(tmp), "utf8").endsWith("\n"), "a fragment with no newline");
    assert.equal(appendWrite(write({ key: "whole", ts_ms: now - 1000 }), { tmp, now }), true);
    assert.equal(spoolBacklog({ tmp, now }).events, 1);
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["whole"],
    );
    assert.equal(out.sent, 1);
  }));

test("sweepExpiredSpools removes a drop count's temporary file a minute old, and keeps a fresh one", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const dropsFile = tmpStatePath("write-spool", `${URL_}|t`, { ext: ".drops.json", tmp });
    const left = `${dropsFile}.4242.a1b2c3.tmp`;
    const live = `${dropsFile}.4243.d4e5f6.tmp`;
    fs.writeFileSync(left, "{}");
    fs.writeFileSync(live, "{}");
    const aged = new Date(now - 2 * 60 * 1000);
    fs.utimesSync(left, aged, aged);
    sweepExpiredSpools({ tmp, now });
    assert.ok(!fs.existsSync(left), "a temporary file a process left");
    assert.ok(fs.existsSync(live), "one a writer may be about to rename");
  }));

test("sweepExpiredSpools leaves a claim whose ctime is young to its owner, whatever its lines' age", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const old = new Date(now - 25 * HOUR);
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
    const claim = claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    fs.utimesSync(claim, old, old);
    assert.equal(sweepExpiredSpools({ tmp, now }), 0);
    assert.deepEqual(claimKeys(tmp), ["stale"]);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 0);
    assert.equal(sweepExpiredSpools({ tmp, now: now + 11 * 60 * 1000 }), 1);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
  }));
