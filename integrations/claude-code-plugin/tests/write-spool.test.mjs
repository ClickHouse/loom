// The write spool (lib/write-spool.mjs): which failed writes wait, how its
// limits trim it, and how a replay settles each line by the server's answer.
// `post` stands in for the server; nothing here opens a socket.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import childProcess, { spawnSync } from "node:child_process";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import os from "node:os";
import path from "node:path";

import { durablePath } from "../lib/durable-state.mjs";
import {
  MAX_AGE_MS,
  MAX_BYTES,
  MAX_EVENTS,
  REPLAY_DEADLINE_MS,
  SPOOLED_OPS,
  appendWrite,
  replayWrites,
  spoolBacklog,
  spoolable,
  sweepExpiredSpools,
  startReplay,
} from "../lib/write-spool.mjs";
import {
  bindProtectionAlias,
  createProtectionRoot,
  flagSession,
  protectSession,
} from "../lib/session-protection.mjs";
import { claimFile, sweepStaleStateFiles, tmpStatePath, writePrivateFile } from "../lib/tmp-state.mjs";
import { assertMode, hostEnv, withEnv } from "./host-env.mjs";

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
    client: "claude-code",
    root: "",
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
    const ok = { memory_key: "obs:s1:1", recorded: body?.turns?.length ?? 0 };
    return typeof a === "number" ? { status: a, body: a < 300 ? ok : null } : a;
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
    assertMode(path.join(tmp, files[0]), 0o600);
    const text = fs.readFileSync(path.join(tmp, files[0]), "utf8");
    assert.ok(!text.includes(TOKEN) && !/authorization|cookie/i.test(text));
    const [line] = lines(tmp);
    assert.deepEqual(Object.keys(line).sort(), [
      "body",
      "client",
      "headers",
      "key",
      "op",
      "root",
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
    JSON.parse = (...a) => (parses.push(1), real(...a));
    try {
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    } finally {
      JSON.parse = real;
    }
    assert.ok(parses.length <= 1, "only the line being added is parsed, never the spool");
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

test("a line of 90 to 100% of the byte cap stays: alone, beside what fits with it, and as the newest of too much", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const sized = (key, share, ts_ms) =>
      appendWrite(write({ key, body: { big: "x".repeat(Math.floor(MAX_BYTES * share)) }, ts_ms }), { tmp, now });
    const evicted = () => spoolBacklog({ tmp, now }).drops.evicted;
    assert.equal(sized("large", 0.95, now - 3000), true);
    assert.equal(appendWrite(write({ key: "small", ts_ms: now - 2000 }), { tmp, now }), true);
    assert.deepEqual([keys(tmp), evicted()], [["large", "small"], 0]);
    assert.equal(sized("larger", 0.96, now - 1000), true);
    assert.deepEqual([keys(tmp), evicted()], [["larger"], 2]);
  }));

/** The spool's live keys, its drops, and whether an append of `line` rewrote the file. */
function appended(tmp, now, line) {
  const { ino } = fs.statSync(spoolFile(tmp));
  assert.equal(appendWrite(write(line), { tmp, now }), true);
  const { events, drops } = spoolBacklog({ tmp, now });
  return { events, expired: drops.expired, evicted: drops.evicted, rewrote: fs.statSync(spoolFile(tmp)).ino !== ino };
}
const many = (count, ts_ms) => Array.from({ length: count }, (_, i) => ({ key: `live-${i}`, ts_ms: ts_ms + i }));

test("a line that expires in a full spool leaves room for one write: 2,000 stay and none is evicted", () =>
  inTmp(({ tmp }) => {
    const sent = Date.now();
    assert.equal(appendWrite(write({ key: "first", ts_ms: sent }), { tmp, now: sent }), true);
    seed(tmp, many(MAX_EVENTS - 1, sent + 10_000));
    const now = sent + MAX_AGE_MS + 1000;
    assert.equal(spoolBacklog({ tmp, now }).events, MAX_EVENTS - 1);
    const out = appended(tmp, now, { key: "last", ts_ms: now });
    assert.deepEqual(out, { events: MAX_EVENTS, expired: 1, evicted: 0, rewrote: true });
    assert.equal(lines(tmp).length, MAX_EVENTS, "the expired line left the file");
  }));

for (const [what, extra] of [
  ["a fragment", '{"v":1,"ts_ms":17\n'],
  ["a second copy of a write", null],
]) {
  test(`${what} in a full spool evicts no write`, () =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      seed(tmp, many(MAX_EVENTS - 1, now - HOUR));
      fs.appendFileSync(spoolFile(tmp), extra ?? `${fs.readFileSync(spoolFile(tmp), "utf8").split("\n")[0]}\n`);
      const out = appended(tmp, now, { key: "last", ts_ms: now });
      assert.deepEqual(out, { events: MAX_EVENTS, expired: 0, evicted: 0, rewrote: true });
      assert.equal(lines(tmp).length, MAX_EVENTS);
      const drops = tmpStatePath("write-spool", `${URL_}|t`, { ext: ".drops.json", tmp });
      assert.equal(fs.existsSync(drops), false, "nothing was dropped, so no count is written");
    }));
}

test("bytes that are no live line do not evict one from a spool near the byte cap", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const big = (share) => ({ big: "x".repeat(Math.floor(MAX_BYTES * share)) });
    seed(tmp, [
      { key: "stale", ts_ms: now - 25 * HOUR, body: big(0.05) },
      { key: "one", ts_ms: now - 3000, body: big(0.45) },
      { key: "two", ts_ms: now - 2000, body: big(0.45) },
    ]);
    // The expired line, a fragment and blank lines take the file past the cap; what is live is at 95% of it.
    fs.appendFileSync(spoolFile(tmp), `{"v":1,"body":"${"y".repeat(MAX_BYTES * 0.05)}\n${"\n".repeat(1000)}`);
    const out = appended(tmp, now, { key: "last", ts_ms: now, body: big(0.05) });
    assert.deepEqual(out, { events: 3, expired: 1, evicted: 0, rewrote: true });
    assert.deepEqual(keys(tmp), ["one", "two", "last"]);
    assert.ok(fs.statSync(spoolFile(tmp)).size <= MAX_BYTES);
  }));

test("a spool at exactly 2,000 writes is not rewritten; one more cuts it to 1,800", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(tmp, many(MAX_EVENTS - 1, now - HOUR));
    const full = appended(tmp, now, { key: "last", ts_ms: now });
    assert.deepEqual(full, { events: MAX_EVENTS, expired: 0, evicted: 0, rewrote: false });
    const over = appended(tmp, now, { key: "over", ts_ms: now + 1 });
    assert.deepEqual(over, { events: 1800, expired: 0, evicted: 201, rewrote: true });
    assert.deepEqual(keys(tmp).slice(-2), ["last", "over"]);
    assert.equal(appended(tmp, now, { key: "next", ts_ms: now + 2 }).rewrote, false);
  }));

test("a put-back that meets an expired line among newer appends evicts no live write", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const half = MAX_EVENTS / 2;
    seed(tmp, many(half, now - 2 * HOUR));
    const post = async () => {
      seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
      seed(
        tmp,
        many(half, now - HOUR).map((l) => ({ ...l, key: `new-${l.key}` })),
      );
      return DOWN;
    };
    await replayWrites({ tmp, now, post, isOff: () => false });
    assert.equal(lines(tmp).length, MAX_EVENTS);
    const { drops } = spoolBacklog({ tmp, now });
    assert.deepEqual([drops.expired, drops.evicted], [1, 0]);
  }));

/** Before the `at`-th links into the spool (1 is the first), run `append(at)`; returns the calls so far. */
const beforeLinks = (t, tmp, at, append) => {
  const real = fs.linkSync;
  let links = 0;
  const ran = [];
  t.mock.method(fs, "linkSync", (from, to) => {
    if (to === spoolFile(tmp) && at.includes((links += 1))) {
      ran.push(links);
      append(links);
    }
    return real(from, to);
  });
  return ran;
};

// A second writer makes the second link fail too: the caps apply to the full set again, not to what the first try kept.
for (const [what, count, size, writers] of [
  ["one write appended while a trim puts the spool back does not take it past 2,000 lines", MAX_EVENTS, 0, [1]],
  ["one write appended while a trim puts the spool back does not take it past 8 MiB", 1600, 5242, [1]],
  ["two writes appended while a trim puts the spool back are one eviction, counted once", MAX_EVENTS, 0, [1, 2]],
]) {
  test(what, (t) =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      // Padded to `size` bytes, newline included, when the case is about bytes.
      const sized = (key, ts_ms) => {
        const line = (pad) => write({ key, ts_ms, headers: {}, body: { pad } });
        const base = Buffer.byteLength(JSON.stringify({ v: 1, ...line("") })) + 1;
        return line("x".repeat(Math.max(0, size - base)));
      };
      const append = (key, ts_ms) => assert.equal(appendWrite(sized(key, ts_ms), { tmp, now }), true);
      seed(tmp, [
        sized("stale", now - 25 * HOUR),
        ...Array.from({ length: count - 1 }, (_, i) => sized(`live-${i}`, now - HOUR + i)),
      ]);
      if (size) assert.equal(fs.statSync(spoolFile(tmp)).size, count * size);
      const ran = beforeLinks(t, tmp, writers, (i) => append(`during-${i}`, now + i));
      append("first", now);
      t.mock.restoreAll();
      assert.deepEqual(ran, writers);
      // Past a cap, cut to 90% of it.
      const keep = size ? Math.floor((MAX_BYTES * 0.9) / size) : MAX_EVENTS * 0.9;
      assert.equal(lines(tmp).length, keep);
      assert.ok(fs.statSync(spoolFile(tmp)).size <= MAX_BYTES);
      assert.deepEqual(keys(tmp).slice(-1 - writers.length), ["first", ...writers.map((i) => `during-${i}`)]);
      const { drops } = spoolBacklog({ tmp, now });
      assert.deepEqual([drops.expired, drops.evicted], [1, count + writers.length - keep]);
      assert.deepEqual(named(tmp, CLAIM_RE), []);
    }),
  );
}

test("a replay's put-back is within the caps when it is linked, and counts what it dropped once", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, many(MAX_EVENTS - 1, now - HOUR));
    const post = async () => {
      seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
      return DOWN;
    };
    // The first write fills the spool. One before a third link would find it published and being trimmed.
    const ran = beforeLinks(t, tmp, [1, 3], (i) => seed(tmp, [{ key: `during-${i}`, ts_ms: now + i }]));
    await replayWrites({ tmp, now, post, isOff: () => false });
    t.mock.restoreAll();
    assert.equal(lines(tmp).length, MAX_EVENTS);
    assert.deepEqual(ran, [1], "one link failed, and the next one ended the put-back");
    const { drops } = spoolBacklog({ tmp, now });
    assert.deepEqual([drops.expired, drops.evicted], [1, 0]);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("a trim that keeps nothing leaves no spool and no claim, and counts the drop", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    assert.equal(appendWrite(write({ ts_ms: now - 25 * HOUR }), { tmp, now }), true);
    assert.deepEqual([...named(tmp, SPOOL_RE), ...named(tmp, CLAIM_RE)], []);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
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

test("an append whose claimed file is gone keeps its line though a new spool gets that file's inode number", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const spool = spoolFile(tmp);
    seed(tmp, [{ key: "old", ts_ms: now - 2000 }]);
    const { ino } = fs.statSync(spool);
    const real = { write: fs.writeSync, close: fs.closeSync, stat: fs.statSync, fstat: fs.fstatSync };
    let fd = 0;
    let reused = 0;
    // A replayer claims the spool, reads it and removes its claim just before the line lands.
    t.mock.method(fs, "writeSync", (...args) => {
      if (!fd) {
        fd = args[0];
        fs.unlinkSync(claimFile(spool, { kind: "write-spool-claim", ext: ".writes.jsonl", tmp }));
      }
      return real.write(...args);
    });
    // The close frees the inode, and another writer's new spool gets its number.
    t.mock.method(fs, "closeSync", (f) => {
      real.close(f);
      if (f === fd && !reused) {
        reused = -1; // writeFileSync closes through here too
        fs.writeFileSync(
          spool,
          `${JSON.stringify({ v: 1, ts_ms: now, srv: URL_, tid: "t", op: "observe.record", key: "other" })}\n`,
          { mode: 0o600 },
        );
        reused = real.stat(spool).ino;
      }
    });
    const renumbered = (st) => (st && st.ino === reused ? Object.assign(st, { ino }) : st);
    t.mock.method(fs, "statSync", (...args) => renumbered(real.stat(...args)));
    t.mock.method(fs, "fstatSync", (...args) => renumbered(real.fstat(...args)));
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    t.mock.restoreAll();
    assert.ok(reused, "the number was reused");
    assert.deepEqual(keys(tmp), ["other", "new"]);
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
      body: { memory_key: committed.get(headers["Idempotency-Key"]) },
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
    const out = await replayWrites({ tmp, now, post: s.post, isOff: ({ session_id: id }) => id === "off-1" });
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

const ONE = "11111111-1111-4111-8111-111111111111";
const TWO = "22222222-2222-4222-8222-222222222222";

test("replay drops the lines of a session the session rule flagged, and sends another's", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    // Codex's session, replayed from a Claude Code hook's environment.
    const root = createProtectionRoot();
    bindProtectionAlias(root, "codex", ONE);
    assert.ok(flagSession("codex", ONE));
    appendWrite(write({ key: "one", session_id: ONE, client: "codex", ts_ms: now - 3000 }), { tmp, now });
    appendWrite(write({ key: "two", session_id: TWO, ts_ms: now - 2000 }), { tmp, now });
    // A child of a flagged session's shell keeps no alias: its line names the root.
    appendWrite(write({ key: "child", session_id: "child", root: root.id, ts_ms: now - 1000 }), { tmp, now });
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["two"],
    );
    assert.deepEqual([out.sent, out.off_record, out.kept], [1, 2, 0]);
    assert.deepEqual(lines(tmp), []);
  }));

test("a session flagged during a pass sends no later line and leaves none on disk", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const root = createProtectionRoot();
    bindProtectionAlias(root, "claude-code", ONE);
    const seeded = [
      ["b1", TWO],
      ["a1", ONE],
      ["b2", TWO],
      ["a2", ONE],
    ];
    for (const [i, [key, session_id]] of seeded.entries())
      appendWrite(write({ key, session_id, ts_ms: now - 4000 + i }), { tmp, now });
    const s = server((key) => {
      if (key === "b1") protectSession(root);
      return key === "b2" ? DOWN : 200;
    });
    const out = await replayWrites({ tmp, now, post: s.post });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["b1", "b2"],
    );
    // a1 before its post, a2 before the put-back.
    assert.deepEqual([out.off_record, keys(tmp)], [2, ["b2"]]);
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

test("what is left of the deadline is a whole number, which a request's timer needs", (t) =>
  inTmp(
    async ({ tmp }) => {
      let ticks = 0;
      t.mock.method(performance, "now", () => (ticks += 1000.25));
      const now = Date.now();
      t.mock.method(Date, "now", () => now);
      appendWrite(write({ ts_ms: now }), { tmp, now });
      const s = server();
      await replayWrites({ tmp, now, post: s.post, deadlineMs: 5000, isOff: () => false });
      t.mock.restoreAll();
      assert.deepEqual(
        s.calls.map((c) => c.timeoutMs),
        [3999],
      );
    },
    { LOOM_HOOK_TIMEOUT_MS: "60000" },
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
      const post = () => {
        console.log("posting");
        setTimeout(() => process.exit(0), 50);
        return new Promise(() => {});
      };
      await replayWrites({ post, isOff: () => false });`;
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

const runUnknown = { status: 422, body: { detail: { code: "VALIDATION_FAILED", reason: "derivation_unknown" } } };
const cited = (i) => write({ ts_ms: Date.now() - 1000 + i, body: { text: `cited ${i}`, derived_from_run: "R" } });

test("a replayed line whose cited run the server does not know goes once more without it, and none is dropped", () =>
  inTmp(async ({ tmp }) => {
    const ws = [cited(0), cited(1)];
    for (const w of ws) appendWrite(w, { tmp });
    const calls = [];
    const post = async (_op, body, { headers }) => {
      calls.push([headers["Idempotency-Key"], body]);
      return body.derived_from_run ? runUnknown : { status: 200, body: { memory_key: "obs:s1:1" } };
    };
    const out = await replayWrites({ tmp, post, isOff: () => false });
    assert.deepEqual(calls, [
      [ws[0].key, ws[0].body],
      [ws[0].key, { text: "cited 0" }],
      [ws[1].key, { text: "cited 1" }],
    ]);
    assert.equal(out.sent, 2);
    assert.equal(out.refused, 0);
    assert.deepEqual(keys(tmp), []);
  }));

test("a write to a server URL that holds a password never reaches the disk", () =>
  inTmp(({ tmp }) => {
    for (const at of ["https://", "https:/", "https:///", "https:\\\\"]) {
      // The URL parser ends the host at the # and the ?, and then finds no password.
      for (const user of ["user:pw", "admin:2024#secret", "admin:2024?secret"]) {
        assert.equal(appendWrite(write({ srv: `${at}${user}@loom.example` }), { tmp }), false, `${at}${user}`);
      }
    }
    assert.deepEqual(named(tmp, SPOOL_RE), []);
  }));

test("a deadline or an off-record switch during the refusal of a cited run stops the second post", (t) =>
  inTmp(async ({ tmp }) => {
    let clock = Date.now();
    t.mock.method(Date, "now", () => clock);
    t.mock.method(performance, "now", () => 0);
    for (const stop of ["deadline", "off"]) {
      const w = { ...cited(0), session_id: stop, tid: "t" };
      appendWrite(w, { tmp });
      let off = false;
      const s = server(() => {
        if (stop === "deadline") clock += 5000;
        else off = true;
        return runUnknown;
      });
      const out = await replayWrites({ tmp, post: s.post, deadlineMs: 1000, isOff: () => off });
      assert.equal(s.calls.length, 1, stop);
      // Past the deadline the line waits; off the record it leaves the disk in this pass.
      const waits = stop === "deadline";
      assert.deepEqual([out.kept, out.off_record], waits ? [1, 0] : [0, 1], stop);
      assert.deepEqual(
        lines(tmp).map((l) => l.body),
        waits ? [w.body] : [],
        stop,
      );
      fs.rmSync(spoolFile(tmp), { force: true });
    }
  }));

test("a line whose session goes off the record during a post that got no answer is dropped, and the next one waits", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const [a, b] = ["a", "b"].map((id, i) => write({ session_id: id, ts_ms: now - 1000 + i }));
    for (const w of [a, b]) appendWrite(w, { tmp, now });
    const off = new Set();
    const s = server((_k, i) => {
      if (i === 0) off.add("a");
      return DOWN;
    });
    const out = await replayWrites({ tmp, now, post: s.post, isOff: ({ session_id: id }) => off.has(id) });
    assert.equal(s.calls.length, 2);
    assert.deepEqual([out.off_record, out.kept], [1, 1]);
    assert.deepEqual(keys(tmp), [b.key]);
  }));

test("a replay that stops early still drops the off-record lines it did not reach, and leaves another token's", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "a", session_id: "a", ts_ms: now - 4000 },
      { key: "b", session_id: "b", ts_ms: now - 3000 },
      { key: "c", session_id: "c", ts_ms: now - 2000 },
      { key: "theirs", tid: "u", session_id: "b", ts_ms: now - 1000 },
    ]);
    const s = server(() => RETRY);
    const out = await replayWrites({ tmp, now, post: s.post, isOff: ({ session_id: id }) => id === "b" });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["a"],
    );
    assert.deepEqual([out.kept, out.off_record], [3, 1]);
    assert.deepEqual(keys(tmp), ["a", "c"]);
    assert.deepEqual(
      lines(tmp, "u").map((l) => l.key),
      ["theirs"],
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.off_record, 1);
  }));

test("a replay drops an off-record line whose plane is off, one switched off after the pass kept it too", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "off", session_id: "off", ts_ms: now - 4000 },
      { key: "later", session_id: "later", ts_ms: now - 3000 },
      { key: "waits", session_id: "on", ts_ms: now - 2000 },
      { key: "usage", op: "cost.record_turns", session_id: "on", ts_ms: now - 1000 },
    ]);
    const off = new Set(["off"]);
    const s = server(() => {
      off.add("later");
      return 200;
    });
    const out = await replayWrites({
      tmp,
      now,
      post: s.post,
      isOff: ({ session_id: id }) => off.has(id),
      allowed: (op) => op === "cost.record_turns",
    });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["usage"],
    );
    assert.deepEqual([out.sent, out.kept, out.off_record], [1, 1, 2]);
    assert.deepEqual(keys(tmp), ["waits"]);
    assert.equal(spoolBacklog({ tmp, now }).drops.off_record, 2);
  }));

test("a usage write answered 200 with nothing recorded counts as a drop, and the lines behind it wait", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const turns = [{ message_id: "m1" }];
    seed(tmp, [
      { key: "stored", op: "cost.record_turns", body: { turns }, ts_ms: now - 5000 },
      { key: "empty", op: "cost.record_turns", body: { turns: [] }, ts_ms: now - 4000 },
      { key: "lost", op: "cost.record_turns", body: { turns }, ts_ms: now - 3000 },
      { key: "usage", op: "cost.record_turns", body: { turns }, ts_ms: now - 2000 },
      { key: "event", ts_ms: now - 1000 },
    ]);
    const s = server((key) => ({ status: 200, body: { recorded: key === "stored" ? 1 : 0 } }));
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["stored", "empty", "lost"],
    );
    assert.deepEqual([out.sent, out.refused, out.kept], [2, 1, 2]);
    assert.deepEqual(keys(tmp), ["usage", "event"]);
    assert.equal(spoolBacklog({ tmp, now }).drops.refused, 1);
  }));

test("a 200 that is not Loom's answer ends no observation, and stops the pass", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const ws = [0, 1].map((i) => write({ ts_ms: now - 2000 + i }));
    for (const w of ws) appendWrite(w, { tmp, now });
    for (const body of [null, [], { status: "maintenance" }]) {
      const s = server(() => ({ status: 200, body }));
      const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
      assert.equal(s.calls.length, 1);
      assert.deepEqual([out.sent, out.kept], [0, 2]);
      assert.deepEqual(keys(tmp), ws.map((w) => w.key));
    }
  }));

test("a usage write whose 200 has no count that can be read waits under its key, and so do the lines behind it", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const turns = [{ message_id: "m1" }];
    seed(tmp, [
      { key: "cut", op: "cost.record_turns", body: { turns }, ts_ms: now - 2000 },
      { key: "next", op: "cost.record_turns", body: { turns }, ts_ms: now - 1000 },
    ]);
    for (const body of [null, {}]) {
      const cut = server(() => ({ status: 200, body }));
      const out = await replayWrites({ tmp, now, post: cut.post, isOff: () => false });
      assert.deepEqual(
        cut.calls.map((c) => c.key),
        ["cut"],
      );
      assert.deepEqual([out.sent, out.refused, out.kept], [0, 0, 2]);
      assert.deepEqual(keys(tmp), ["cut", "next"]);
    }
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual([out.sent, out.kept], [2, 0]);
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["cut", "next"],
    );
  }));

test("replay expires a line two minutes before the server's record of its key does", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(
      tmp,
      [
        { key: "inside-margin", ts_ms: now - MAX_AGE_MS + 90_000 },
        { key: "before-margin", ts_ms: now - MAX_AGE_MS + 150_000 },
      ].reverse(),
    );
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["before-margin"],
    );
    assert.equal(out.expired, 1);
  }));

test("replay's deadline counts the claim and read, so no post starts or waits past the server's record of its key", (t) =>
  inTmp(async ({ tmp }) => {
    let clock = Date.now();
    const sentAt = clock - 86_279_900;
    seed(
      tmp,
      Array.from({ length: 60 }, (_, i) => ({ key: `late-${i}`, ts_ms: sentAt })),
    );
    const realRead = fs.readFileSync;
    let slow = 1;
    t.mock.method(Date, "now", () => clock);
    // Reading the claim takes two seconds, and each post one.
    t.mock.method(fs, "readFileSync", (...args) => {
      const got = realRead(...args);
      if (slow && String(got).startsWith('{"v":1,')) {
        slow = 0;
        clock += 2000;
      }
      return got;
    });
    const ages = [];
    const s = server(() => {
      ages.push(clock - sentAt);
      clock += 1000;
      return 200;
    });
    const out = await replayWrites({ tmp, post: s.post, isOff: () => false });
    t.mock.restoreAll();
    assert.equal(slow, 0, "the claim was read");
    // Ages only grow, so the last post started oldest.
    const limit = MAX_AGE_MS - REPLAY_DEADLINE_MS;
    assert.ok(ages.at(-1) < limit, `the last post started at age ${ages.at(-1)}`);
    for (const [i, age] of ages.entries()) {
      assert.ok(age + s.calls[i].timeoutMs <= limit, `post ${i} may wait to age ${age + s.calls[i].timeoutMs}`);
    }
    assert.equal(s.calls.length, 58);
    assert.equal(out.kept, 2);
    assert.equal(keys(tmp).length, 2);
    assert.equal(spoolBacklog({ tmp, now: sentAt }).drops.expired, 0);
  }));

test("a session read that uses up the time left stops the post, so none starts past the server's record of its key", (t) =>
  inTmp(async ({ tmp }) => {
    let clock = Date.now();
    seed(tmp, [{ key: "late", ts_ms: clock - 86_279_900 }]);
    t.mock.method(Date, "now", () => clock);
    const reads = [59_900, 201];
    const isOff = () => {
      clock += reads.shift() ?? 0;
      return false;
    };
    const s = server();
    const out = await replayWrites({ tmp, post: s.post, isOff });
    t.mock.restoreAll();
    assert.deepEqual(reads, [], "both reads were made");
    assert.equal(s.calls.length, 0);
    assert.equal(out.kept, 1);
    assert.deepEqual(keys(tmp), ["late"]);
  }));

test("a wall clock set back during a pass does not extend its deadline", (t) =>
  inTmp(async ({ tmp }) => {
    let wall = Date.now();
    let ticks = performance.now();
    seed(tmp, [
      { key: "one", ts_ms: wall - 2000 },
      { key: "two", ts_ms: wall - 1000 },
    ]);
    t.mock.method(Date, "now", () => wall);
    t.mock.method(performance, "now", () => ticks);
    const s = server(() => {
      ticks += REPLAY_DEADLINE_MS + 1;
      wall -= HOUR;
      return 200;
    });
    const out = await replayWrites({ tmp, post: s.post, isOff: () => false });
    t.mock.restoreAll();
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["one"],
    );
    assert.equal(out.kept, 1);
    assert.deepEqual(keys(tmp), ["two"]);
  }));

test("a replay marker and a claim from before the clock was set back hold off no replay", () =>
  inTmp(async ({ tmp }) => {
    const ahead = Date.now();
    const now = ahead - HOUR;
    const spawn = () => true;
    seed(tmp, [{ key: "waits", ts_ms: now - 1000 }]);
    assert.equal(startReplay({ tmp, now: ahead, spawn }), true);
    assert.equal(startReplay({ tmp, now, spawn }), true, "the marker is an hour ahead");
    assert.equal(startReplay({ tmp, now, spawn }), false, "one started just now");
    // The claim's ctime is the real clock's, so an hour ahead of `now`.
    claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    const later = now + 2 * REPLAY_DEADLINE_MS;
    assert.equal(startReplay({ tmp, now: later, spawn, orphans: true }), true, "the claim is an orphan");
    const s = server();
    await replayWrites({ tmp, now: later, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["waits"],
    );
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }], "u");
    claimFile(spoolFile(tmp, "u"), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    assert.equal(sweepExpiredSpools({ tmp, now }), 1, "the sweep takes such a claim too");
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

test("startReplay renews no agent token while nothing waits, and renews one once a spool or a stale claim does", (t) =>
  inTmp(
    ({ tmp }) => {
      const renew = t.mock.method(childProcess, "execFileSync", () => "");
      syncBuiltinESMExports();
      try {
        const now = Date.now();
        const spawn = () => true;
        const renewals = (at = now) => {
          renew.mock.resetCalls();
          // A failed renewal is noted in the home directory, and none is tried for a while.
          fs.rmSync(path.join(tmp, "home", ".loom"), { recursive: true, force: true });
          startReplay({ tmp, now: at, spawn, orphans: true });
          return renew.mock.callCount();
        };
        assert.equal(renewals(), 0, "an empty directory");
        seed(tmp, [{ key: "waits", ts_ms: now }]);
        assert.equal(renewals(), 1, "a spool");
        claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
        assert.equal(renewals(), 0, "a claim still being replayed");
        assert.equal(renewals(now + 11 * 60 * 1000), 1, "a stale claim");
      } finally {
        renew.mock.restore();
        syncBuiltinESMExports();
      }
    },
    { LOOM_API_KEY: undefined, LOOM_CLIENT_ID: "agent", LOOM_WORKLOAD_TOKEN: "proof" },
  ));

test("a replay that claims the spool between a trim's stat and its read leaves the appended line in the claim", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    // A day-old first line sends the trim to read the spool's first bytes.
    seed(tmp, [{ key: "stale", ts_ms: now - 25 * HOUR }]);
    const spool = spoolFile(tmp);
    const real = fs.openSync;
    let armed = true;
    t.mock.method(fs, "openSync", (...args) => {
      // The first read-only open is the trim's scan.
      if (armed && args[0] === spool && !(args[1] & fs.constants.O_WRONLY)) {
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
    // The spool's path becomes a hard link: the put-back claims it, cannot read it, and gives up.
    const post = async () => {
      fs.writeFileSync(planted, "");
      fs.linkSync(planted, spool);
      return DOWN;
    };
    const out = await replayWrites({ tmp, now, post, isOff: () => false });
    assert.equal(out.kept, 1);
    assert.equal(fs.existsSync(spool), false, "the link was moved out of the spool's path");
    const claims = named(tmp, CLAIM_RE).map((f) => path.join(tmp, f));
    const [claim] = claims.filter((f) => /"key":"kept"/.test(fs.readFileSync(f, "utf8")));
    assert.ok(claim, "the claim stays");
    // The planted link's claim is not ours to read: a person removes it.
    for (const f of claims) if (f !== claim) fs.unlinkSync(f);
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

test("each reason's drop count is forgotten a day after its own last drop, and the file goes when all are", () =>
  inTmp(async ({ tmp }) => {
    const t0 = Date.now();
    const replay = (at, isOff) => replayWrites({ tmp, now: at, post: server().post, isOff });
    seed(tmp, [{ key: "planted", op: "memory.delete", ts_ms: t0 }]);
    await replay(t0, () => false);
    seed(tmp, [{ key: "private", ts_ms: t0 + 23 * HOUR }]);
    await replay(t0 + 23 * HOUR, () => true);
    const at = (h) => spoolBacklog({ tmp, now: t0 + h * HOUR }).drops;
    assert.deepEqual([at(23.5).refused, at(23.5).off_record], [1, 1]);
    // 25 h: the refusal is a day and an hour old; the off-record drop, two hours.
    assert.deepEqual([at(25).refused, at(25).off_record], [0, 1]);
    assert.equal(sweepExpiredSpools({ tmp, now: t0 + 25 * HOUR }), 0);
    assert.equal(named(tmp, DROPS_RE).length, 1, "one reason is still inside its day");
    sweepExpiredSpools({ tmp, now: t0 + 48 * HOUR });
    assert.deepEqual(named(tmp, DROPS_RE), []);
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
    assertMode(path.join(tmp, drops), 0o600);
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
const failNextRead = (t, tmp) => {
  const real = fs.readFileSync;
  let failed = false;
  t.mock.method(fs, "readFileSync", (...args) => {
    // The line scan before a trim reads with no claim yet: the read that fails is a claim's.
    if (failed || !named(tmp, CLAIM_RE).length) return real(...args);
    failed = true;
    throw Object.assign(new Error("input/output error"), { code: "EIO" });
  });
};

test("a replay that cannot read its claim, or a stale one, leaves it for the next pass", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    seed(tmp, [{ key: "kept", ts_ms: now - 1000 }]);
    failNextRead(t, tmp);
    const s = server();
    await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.equal(s.calls.length, 0);
    assert.deepEqual(claimKeys(tmp), ["kept"]);
    // A stale claim that cannot be read is taken over again, not dropped.
    failNextRead(t, tmp);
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
    failNextRead(t, tmp);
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
    failNextRead(t, tmp);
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

for (const [what, drop] of [
  ["the sweep", (tmp, now) => sweepExpiredSpools({ tmp, now })],
  ["an append's trim", (tmp, now) => appendWrite(write({ key: "new", ts_ms: now }), { tmp, now })],
]) {
  test(`${what} counts an expired write held twice once`, () =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      const old = { key: "old", ts_ms: now - 25 * HOUR };
      seed(tmp, [old, old]);
      assert.equal(lines(tmp).length, 2);
      drop(tmp, now);
      assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    }));
}

test("the sweep counts an expired write that the spool and a stale claim both hold once", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const old = { key: "old", ts_ms: now - 25 * HOUR };
    seed(tmp, [old]);
    claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    seed(tmp, [old]);
    const later = now + 11 * 60 * 1000;
    assert.equal(sweepExpiredSpools({ tmp, now: later }), 2);
    assert.equal(spoolBacklog({ tmp, now: later }).drops.expired, 1);
  }));

test("the sweep counts that write once beside a fresh line, also when the claim's name sorts first", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    const both = [
      { key: "old", ts_ms: now - 25 * HOUR },
      { key: "fresh", ts_ms: now - HOUR },
    ];
    const tid = Array.from({ length: 200 }, (_, i) => `t${i}`).find((t) =>
      /^loom-write-spool-[d-f]/.test(path.basename(spoolFile(tmp, t))),
    );
    seed(tmp, both, tid);
    claimFile(spoolFile(tmp, tid), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    seed(tmp, both, tid);
    const later = now + 11 * 60 * 1000;
    sweepExpiredSpools({ tmp, now: later });
    assert.equal(spoolBacklog({ tmp, now: later }).drops.expired, 1);
    assert.deepEqual(
      lines(tmp, tid).map((l) => l.key),
      ["fresh"],
    );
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

test("an append keeps its line when another writer's fragment lands just before it, or it is cut short and one lands after", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const real = fs.writeSync;
    seed(tmp, [{ key: "seed", ts_ms: now - 3000 }]);
    const once = (first) => {
      let calls = 0;
      t.mock.method(fs, "writeSync", (fd, data, ...rest) => {
        calls += 1;
        return calls === 1 ? first(fd, data) : real(fd, data, ...rest);
      });
    };
    once((fd, data) => {
      real(fd, '{"v":1,"ts_ms":');
      return real(fd, data);
    });
    assert.equal(appendWrite(write({ key: "after", ts_ms: now - 2000 }), { tmp, now }), true);
    t.mock.restoreAll();
    once((fd, data) => {
      const part = real(fd, Buffer.from(data), 0, 20);
      real(fd, '\n{"v":1,"ts_ms":\n');
      return part;
    });
    assert.equal(appendWrite(write({ key: "cut", ts_ms: now - 1000 }), { tmp, now }), true);
    t.mock.restoreAll();
    const s = server();
    const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["seed", "after", "cut"],
    );
    assert.equal(out.sent, 3);
  }));

test("appends up to the cap evict nothing: the empty line before each is no write", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    for (let i = 0; i < MAX_EVENTS; i += 1) appendWrite(write({ ts_ms: now - MAX_EVENTS + i }), { tmp, now });
    const b = spoolBacklog({ tmp, now });
    assert.deepEqual([b.events, b.drops.evicted], [MAX_EVENTS, 0]);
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

test("a replay that puts a write back behind one appended while its post was in flight keeps the spool oldest first, and the sweep finds the old line", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    assert.equal(appendWrite(write({ key: "a", ts_ms: now - 23 * HOUR }), { tmp, now }), true);
    // B lands in a new spool while A's post is in flight, and the post then fails.
    const post = async () => {
      assert.equal(appendWrite(write({ key: "b", ts_ms: now }), { tmp, now }), true);
      return RETRY;
    };
    const out = await replayWrites({ tmp, now, post, isOff: () => false });
    assert.equal(out.kept, 1);
    assert.deepEqual(keys(tmp), ["a", "b"]);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
    assert.deepEqual(fs.readdirSync(tmp).sort(), ["home", path.basename(spoolFile(tmp))], "no temporary file stays");
    // Two hours on, A is past its day: the file's first line says so, and B stays.
    const later = now + 2 * HOUR;
    assert.equal(sweepExpiredSpools({ tmp, now: later }), 1);
    assert.deepEqual(keys(tmp), ["b"]);
    assert.equal(spoolBacklog({ tmp, now: later }).drops.expired, 1);
  }));

test("a put-back that fails after one complete write leaves no line twice: the next replay keeps every write once", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const items = Array.from({ length: MAX_EVENTS }, (_, i) => ({ key: `k-${i}`, ts_ms: now - 5000 + i }));
    seed(tmp, items);
    const spool = spoolFile(tmp);
    const real = fs.writeSync;
    const realLink = fs.linkSync;
    let first = true;
    // The put-back's first write completes; then the disk fails, and the link into place with it.
    const post = async () => {
      t.mock.method(fs, "writeSync", (...args) => {
        if (first) {
          first = false;
          return real(...args);
        }
        throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
      });
      t.mock.method(fs, "linkSync", (from, to) => {
        if (to === spool) throw Object.assign(new Error("input/output error"), { code: "EIO" });
        return realLink(from, to);
      });
      return RETRY;
    };
    await replayWrites({ tmp, now, post, isOff: () => false });
    t.mock.restoreAll();
    assert.equal(claimText(tmp).split("\n").filter(Boolean).length, MAX_EVENTS, "the claim holds every line");
    assert.ok(!fs.readdirSync(tmp).some((f) => f.endsWith(".tmp")), "no temporary file stays");
    // Restored disk, a stale claim, and the server still down.
    await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: server(() => RETRY).post, isOff: () => false });
    assert.deepEqual(
      keys(tmp),
      items.map((i) => i.key),
    );
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 0);
    assert.deepEqual(named(tmp, CLAIM_RE), []);
  }));

test("a replay posts a write once when the spool and a stale claim both hold it", () =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const item = (key, i) => ({ key, ts_ms: now - 3000 + i });
    seed(tmp, [item("a", 0), item("b", 1)]);
    claimFile(spoolFile(tmp), { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
    seed(tmp, [item("a", 0)]);
    const s = server();
    const out = await replayWrites({ tmp, now: now + 11 * 60 * 1000, post: s.post, isOff: () => false });
    assert.deepEqual(
      s.calls.map((c) => c.key),
      ["a", "b"],
    );
    assert.equal(out.sent, 2);
    assert.deepEqual(fs.readdirSync(tmp), ["home"]);
  }));

/** Make every open of `spool` for writing find the path removed once the open is done, `times` times. */
const removeAfterOpen = (t, spool, times) => {
  const real = fs.openSync;
  let left = times;
  t.mock.method(fs, "openSync", (...args) => {
    const fd = real(...args);
    if (left > 0 && args[0] === spool && typeof args[1] === "number" && args[1] & fs.constants.O_WRONLY) {
      left -= 1;
      fs.unlinkSync(spool);
    }
    return fd;
  });
};

test(
  "an append whose file a sweep removed after the open opens the path again",
  { skip: process.platform === "win32" },
  (t) =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      seed(tmp, [{ key: "old", ts_ms: now - 25 * HOUR }]);
      removeAfterOpen(t, spoolFile(tmp), 1);
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
      t.mock.restoreAll();
      assert.deepEqual(keys(tmp), ["new"]);
      assert.deepEqual(named(tmp, CLAIM_RE), []);
    }),
);

test(
  "an append that finds its file removed on every try fails and leaves no spool",
  { skip: process.platform === "win32" },
  (t) =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      seed(tmp, [{ key: "old", ts_ms: now - 25 * HOUR }]);
      removeAfterOpen(t, spoolFile(tmp), Infinity);
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), false);
      t.mock.restoreAll();
      assert.deepEqual(named(tmp, SPOOL_RE), []);
      assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 1, "the write that was lost is counted");
    }),
);

test("a writer that creates a fresh spool before a put-back publishes its merge keeps its line, and every line stays oldest first", (t) =>
  inTmp(async ({ tmp }) => {
    const now = Date.now();
    const spool = spoolFile(tmp);
    assert.equal(appendWrite(write({ key: "a", ts_ms: now - 2000 }), { tmp, now }), true);
    // As the put-back publishes its merge of A, a hook appends B to a spool it creates.
    let armed = true;
    for (const name of ["linkSync", "renameSync"]) {
      const real = fs[name];
      t.mock.method(fs, name, (from, to) => {
        if (armed && to === spool) {
          armed = false;
          assert.equal(appendWrite(write({ key: "b", ts_ms: now - 1000 }), { tmp, now }), true);
        }
        return real(from, to);
      });
    }
    await replayWrites({ tmp, now, post: server(() => RETRY).post, isOff: () => false });
    t.mock.restoreAll();
    assert.equal(armed, false, "the writer ran before the publish");
    assert.deepEqual(keys(tmp), ["a", "b"]);
    assert.deepEqual(fs.readdirSync(tmp).sort(), ["home", path.basename(spool)], "no claim or temporary file stays");
  }));

test(
  "an append that opens the spool while a temporary name still links it waits and writes",
  { skip: process.platform === "win32" },
  (t) =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      seed(tmp, [{ key: "old", ts_ms: now - 1000 }]);
      const spool = spoolFile(tmp);
      const extra = path.join(tmp, "extra-name");
      fs.linkSync(spool, extra);
      const real = fs.openSync;
      let opens = 0;
      // The other name goes away before the second open, as a put-back unlinks its temporary file.
      t.mock.method(fs, "openSync", (...args) => {
        if (args[0] === spool && typeof args[1] === "number" && args[1] & fs.constants.O_WRONLY) {
          opens += 1;
          if (opens === 2) fs.unlinkSync(extra);
        }
        return real(...args);
      });
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
      t.mock.restoreAll();
      assert.equal(opens, 2);
      assert.deepEqual(keys(tmp), ["old", "new"]);
    }),
);

test(
  "an append whose linked spool a claim renames away before the second names are looked up starts a new one",
  { skip: process.platform === "win32" },
  (t) =>
    inTmp(({ tmp }) => {
      const now = Date.now();
      seed(tmp, [{ key: "old", ts_ms: now - 1000 }]);
      const spool = spoolFile(tmp);
      fs.linkSync(spool, `${spool}.4242.a1b2c3.tmp`);
      const real = fs.lstatSync;
      let claim = "";
      t.mock.method(fs, "lstatSync", (file, ...rest) => {
        if (file === spool && !claim)
          claim = claimFile(spool, { kind: "write-spool-claim", ext: ".writes.jsonl", tmp });
        return real(file, ...rest);
      });
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
      t.mock.restoreAll();
      assert.ok(claim, "the claim ran");
      assert.deepEqual(keys(tmp), ["new"]);
      assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 0);
    }),
);

test(
  "a temporary name that stays linked to the spool is swept once stale, and the spool works again",
  { skip: process.platform === "win32" },
  () =>
    inTmp(async ({ tmp }) => {
      const now = Date.now();
      seed(tmp, [{ key: "old", ts_ms: now - 1000 }]);
      // A write-back stopped between its link into place and the removal of its temporary name.
      const part = `${spoolFile(tmp)}.4242.a1b2c3.tmp`;
      fs.linkSync(spoolFile(tmp), part);
      assert.equal(fs.statSync(part).nlink, 2);
      assert.equal(sweepExpiredSpools({ tmp, now }), 0);
      assert.ok(fs.existsSync(part), "a young temporary name may still be unlinked by its writer");
      sweepExpiredSpools({ tmp, now: now + 2 * 60 * 1000 });
      assert.ok(!fs.existsSync(part));
      assert.equal(fs.statSync(spoolFile(tmp)).nlink, 1);
      assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
      const s = server();
      const out = await replayWrites({ tmp, now, post: s.post, isOff: () => false });
      assert.deepEqual(
        s.calls.map((c) => c.key),
        ["old", "new"],
      );
      assert.equal(out.sent, 2);
    }),
);

test("an append whose trim fails keeps its line and reports it written", (t) =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(
      tmp,
      Array.from({ length: MAX_EVENTS }, (_, i) => ({ key: `k-${i}`, ts_ms: now - 5000 + i })),
    );
    const spool = spoolFile(tmp);
    const realLink = fs.linkSync;
    // The spool is over its cap, so the append trims it; publishing the trimmed copy fails.
    t.mock.method(fs, "linkSync", (from, to) => {
      if (to === spool) throw Object.assign(new Error("input/output error"), { code: "EIO" });
      return realLink(from, to);
    });
    assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true);
    t.mock.restoreAll();
    assert.ok(claimKeys(tmp).includes("new"), "the line is in the claim the trim left");
    assert.equal(spoolBacklog({ tmp, now }).drops.evicted, 0);
  }));

test("a key appended twice counts as one write waiting", () =>
  inTmp(({ tmp }) => {
    const now = Date.now();
    seed(tmp, [
      { key: "dup", ts_ms: now - 3000 },
      { key: "other", ts_ms: now - 2000 },
      { key: "dup", ts_ms: now - 1000 },
    ]);
    const b = spoolBacklog({ tmp, now });
    assert.equal(b.events, 2);
    assert.equal(b.oldestMs, now - 3000);
  }));

for (const [what, next] of [
  ["append", ({ tmp, now }) => assert.equal(appendWrite(write({ key: "new", ts_ms: now }), { tmp, now }), true)],
  ["replay", () => {}],
]) {
  test(
    `a write-back whose temporary name could not be removed does not wedge the spool for the next ${what}`,
    { skip: process.platform === "win32" },
    (t) =>
      inTmp(async ({ tmp }) => {
        const now = Date.now();
        seed(tmp, [
          { key: "stale", ts_ms: now - 25 * HOUR },
          { key: "old", ts_ms: now - 1000 },
        ]);
        const real = fs.unlinkSync;
        let failed = 0;
        // The removal of the linked temporary name fails once, as a scanner holding the file makes it.
        t.mock.method(fs, "unlinkSync", (file) => {
          if (String(file).endsWith(".tmp") && !failed) {
            failed += 1;
            throw Object.assign(new Error("operation not permitted"), { code: "EPERM" });
          }
          return real(file);
        });
        // The day-old line makes this append trim, which writes the rest back through a temporary name.
        assert.equal(appendWrite(write({ key: "mid", ts_ms: now }), { tmp, now }), true);
        t.mock.restoreAll();
        assert.equal(failed, 1);
        assert.equal(fs.statSync(spoolFile(tmp)).nlink, 2);
        next({ tmp, now });
        const s = server();
        await replayWrites({ tmp, now, post: s.post, isOff: () => false });
        assert.deepEqual(
          s.calls.map((c) => c.key),
          what === "append" ? ["old", "mid", "new"] : ["old", "mid"],
        );
        assert.deepEqual(named(tmp, /\.tmp$/), []);
      }),
  );
}

test("of two writes that fail in reverse order, only the expired one leaves at a sweep or the next append", () =>
  inTmp(({ tmp }) => {
    const sent = Date.now();
    // Each is appended when its request fails, with the time it was sent: the later send failed first.
    const appendBoth = () => {
      appendWrite(write({ key: "later", ts_ms: sent - 1000 }), { tmp, now: sent });
      appendWrite(write({ key: "earlier", ts_ms: sent - 3000 }), { tmp, now: sent });
      assert.deepEqual(keys(tmp), ["later", "earlier"]);
    };
    const now = sent + MAX_AGE_MS - 2000;
    appendBoth();
    sweepExpiredSpools({ tmp, now });
    assert.deepEqual(keys(tmp), ["later"]);
    assert.equal(spoolBacklog({ tmp, now }).drops.expired, 1);
    fs.rmSync(spoolFile(tmp));
    appendBoth();
    assert.equal(appendWrite(write({ key: "next", ts_ms: now }), { tmp, now }), true);
    assert.deepEqual(keys(tmp), ["later", "next"]);
  }));
