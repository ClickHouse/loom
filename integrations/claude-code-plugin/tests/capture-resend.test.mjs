// A write the server holds because the record of the session's reads cannot be
// read (503 `derivation_pending`, or `run_label_unavailable`) is kept whole and
// sent again once it is due, through the citation of the job that held it:
// never rebuilt from the transcript. One session's held writes of one op go one
// at a time, oldest first, and a later post of that op waits behind them.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { HELD_KEEP_MS, durablePath, readDurable, sweepDurable, writeDurable } from "../lib/durable-state.mjs";
import { RESEND_MAX, resendHeld, runFlushJob } from "../lib/flush-job.mjs";
import {
  HELD_MAX,
  claimHeld,
  dueHeld,
  heldAhead,
  heldFor,
  heldMayGo,
  heldWaitMs,
  holdWrite,
} from "../lib/held-writes.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { flagSession, protectionHoldPath, protectionKept } from "../lib/session-protection.mjs";
import { removeFile, sessionStatePath } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";

// Each plugin's copy of the hooks, run as its host starts them: the client is the
// script's last argument, and a Codex shell call's command is an argv array.
const HOSTS = [
  { client: "claude-code", plugin: "..", tool: { tool_name: "Bash", tool_input: { command: "make test" } } },
  {
    client: "codex",
    plugin: "../../codex-plugin",
    tool: { tool_name: "shell", tool_input: { command: ["make", "test"] } },
  },
];
const hook = (plugin, name) => fileURLToPath(new URL(`${plugin}/hooks/${name}`, import.meta.url));
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";
const SERVER = "https://loom.example.com";

const pending = (extra = {}) => ({
  status: 503,
  body: {
    detail: {
      code: "BACKEND_UNAVAILABLE",
      message: "the record of the run's reads could not be read",
      reason: "derivation_pending",
      retry_after_s: 5,
      retryable: true,
      outcome_unknown: false,
      ...extra,
    },
  },
});
const OK = { status: 200, body: { stored: true } };

/** A fresh home whose durable state the held writes go to. */
function home() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-held-")));
  return { dir, env: { HOME: dir } };
}

const heldDir = (env) => path.dirname(durablePath("held", "-", { env }));
const heldFiles = (env) => {
  try {
    return fs.readdirSync(heldDir(env));
  } catch {
    return [];
  }
};
const entries = (env) =>
  heldFiles(env)
    .filter((name) => name.endsWith(".json"))
    .map((name) => readDurable(path.join(heldDir(env), name)).value);

const OBSERVATION = { org: "acme", namespace: "dev", agent: "claude-code", content: "ran the tests", tags: ["t"] };
/** A flusher job's derivation for session `sid`'s writes, which cite their run. */
const cites = (sid) => ({ session_id: sid, cause: "" });
/** The 422 of a write that cites a run, or declares `labels: []`, its writer may not. */
const refusal = (reason) => ({ status: 422, body: { detail: { code: "VALIDATION_FAILED", reason } } });
/** A cursor file kept in memory, starting at `at`. */
function memoryCursor(at) {
  const cursor = new Map([["/c", String(at)]]);
  return { cursor, io: { read: (p) => cursor.get(p) ?? "", write: (p, n) => cursor.set(p, String(n)) } };
}

test("only a 503 for an unreadable record that a resend can pass holds a write", () => {
  assert.equal(heldFor(pending()), true);
  assert.equal(heldFor(pending({ reason: "run_label_unavailable", cause: "store_unavailable" })), true);
  // A run that lost reads passes only from a new run: no resend passes.
  assert.equal(heldFor(pending({ retryable: false, category: "configuration" })), false);
  assert.equal(heldFor(pending({ reason: "governance_outbox_unavailable" })), false);
  assert.equal(heldFor({ status: 422, body: { detail: { reason: "derivation_pending" } } }), false);
  assert.equal(heldFor({ status: 0, body: null, code: "ECONNREFUSED" }), false);
  assert.deepEqual(
    [0, 1, 2, 7, 30].map((n) => heldWaitMs(n)),
    [30_000, 60_000, 120_000, 3_600_000, 3_600_000],
  );
  // Never less than the wait the answer names, at most as long as a write is kept.
  assert.equal(heldWaitMs(0, pending()), 30_000);
  assert.equal(heldWaitMs(0, pending({ retry_after_s: 7200 })), 7_200_000);
  assert.equal(heldWaitMs(1, pending({ retry_after_s: 30 * 24 * 3600 })), HELD_KEEP_MS);
});

test("a post the server holds is kept as it was sent and its cursor is not rolled back", async () => {
  const { cursor, io } = memoryCursor(40);
  const held = [];
  const body = { org: "acme", namespace: "dev", key: "auto/web/main", text: "Goal: ship the parser." };
  const job = {
    posts: [{ op: "session.brief_save", body, headers: { "x-loom-repo": "r" } }],
    cursorPath: "/c",
    advanceTo: 40,
    rollbackTo: 10,
    derivation: cites("s1"),
  };
  const out = await runFlushJob(structuredClone(job), {
    post: async () => pending(),
    cursor: io,
    hold: (...args) => (held.push(args), true),
  });
  assert.deepEqual(out.outcomes, ["refused"]);
  assert.deepEqual(held, [
    ["session.brief_save", body, { headers: { "x-loom-repo": "r" }, derivation: cites("s1"), res: pending() }],
  ]);
  assert.equal(cursor.get("/c"), "40", "the next window starts after the held one");
  // A hold that could not be kept rolls back as any refusal does, and so does a 503 no resend
  // passes: the write of a run that lost reads.
  for (const [answer, hold] of [
    [pending(), () => false],
    [pending({ retryable: false }), () => true],
  ]) {
    cursor.set("/c", "40");
    await runFlushJob(structuredClone(job), { post: async () => answer, cursor: io, hold });
    assert.equal(cursor.get("/c"), "10");
  }
});

test("a held write goes again unchanged once due, with its wait doubled while the server holds it", async () => {
  const { env } = home();
  const now = 1_000_000;
  assert.equal(
    holdWrite("observe.record", OBSERVATION, { res: pending(), serverUrl: SERVER, token: TOKEN, now, env }),
    true,
  );
  const [entry] = entries(env);
  assert.equal(JSON.stringify(entry).includes(TOKEN), false, "the token is kept as a fingerprint");
  assert.deepEqual(dueHeld({ serverUrl: SERVER, token: TOKEN, now: now + 29_999, env }), []);
  // Another server or token never gets it.
  assert.deepEqual(dueHeld({ serverUrl: "https://other.example.com", token: TOKEN, now: now + 30_000, env }), []);
  assert.deepEqual(dueHeld({ serverUrl: SERVER, token: "e30.other.sig", now: now + 30_000, env }), []);

  const sent = [];
  const answers = [pending(), OK];
  const post = async (op, body, headers) => (sent.push([op, body, headers]), answers.shift());
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true };
  assert.deepEqual(await resendHeld(post, { ...opts, now: now + 30_000 }), { sent: 0, held: 1, dropped: 0 });
  const [again] = entries(env);
  assert.equal(again.attempts, 1);
  assert.ok(again.next_ms - Date.now() > 55_000 && again.next_ms - Date.now() <= 60_000);
  // Not due again before its wait.
  assert.deepEqual(await resendHeld(post, { ...opts, now: Date.now() }), { sent: 0, held: 0, dropped: 0 });
  assert.deepEqual(await resendHeld(post, { ...opts, now: Date.now() + 61_000 }), { sent: 1, held: 0, dropped: 0 });
  assert.deepEqual(sent, [
    ["observe.record", OBSERVATION, undefined],
    ["observe.record", OBSERVATION, undefined],
  ]);
  assert.deepEqual(heldFiles(env), [], "a write that landed is gone");
});

test("a resend that never reached the server keeps the write, and one that may have landed drops it", async () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true, now: Date.now() + 31_000 };
  holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env });
  const unreached = async () => ({ status: 0, body: null, code: "SESSION_PROTECTED" });
  assert.deepEqual(await resendHeld(unreached, opts), { sent: 0, held: 1, dropped: 0 });
  assert.equal(entries(env)[0].attempts, 0);
  const reset = async () => ({ status: 0, body: null, code: "ECONNRESET" });
  assert.deepEqual(await resendHeld(reset, { ...opts, now: Date.now() + 31_000 }), { sent: 0, held: 0, dropped: 1 });
  assert.deepEqual(heldFiles(env), []);
  holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env });
  const refused = async () => ({ status: 422, body: { detail: { code: "VALIDATION_FAILED" } } });
  assert.deepEqual(await resendHeld(refused, opts), { sent: 0, held: 0, dropped: 1 });
});

test("a resend refused for now keeps the write, and a final refusal drops it", async () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true };
  const busy = { status: 429, body: { detail: { code: "RATE_LIMITED", retry_after_s: 2 } } };
  const down = pending({ reason: "backend_unavailable", retry_after_s: 600 });
  for (const answer of [busy, down]) {
    for (const name of heldFiles(env)) fs.rmSync(path.join(heldDir(env), name));
    holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env });
    const before = Date.now();
    assert.deepEqual(await resendHeld(async () => answer, { ...opts, now: before + 31_000 }), {
      sent: 0,
      held: 1,
      dropped: 0,
    });
    const [kept] = entries(env);
    assert.equal(kept.attempts, 1);
    assert.ok(kept.next_ms - before >= heldWaitMs(1, answer), answer);
  }
  // A refusal no resend passes, and a write that may have been stored, are dropped.
  for (const answer of [
    pending({ reason: "backend_unavailable", retryable: false }),
    pending({ reason: "backend_unavailable", outcome_unknown: true }),
  ]) {
    for (const name of heldFiles(env)) fs.rmSync(path.join(heldDir(env), name));
    holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env });
    const counts = await resendHeld(async () => answer, { ...opts, now: Date.now() + 31_000 });
    assert.deepEqual([counts, heldFiles(env)], [{ sent: 0, held: 0, dropped: 1 }, []]);
  }
});

test("a held write waits as long as the answer that held it says", () => {
  const { env } = home();
  const now = 1_000_000;
  holdWrite("observe.record", OBSERVATION, {
    serverUrl: SERVER,
    token: TOKEN,
    env,
    now,
    res: pending({ retry_after_s: 7200 }),
  });
  assert.equal(entries(env)[0].next_ms, now + 7_200_000);
  assert.deepEqual(dueHeld({ serverUrl: SERVER, token: TOKEN, now: now + 3_600_000, env }), []);
});

test("a claimed held write is touched, so the sweep leaves it for an hour", () => {
  const { env } = home();
  holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env });
  const [name] = heldFiles(env);
  const file = path.join(heldDir(env), name);
  const old = (Date.now() - 2 * 3600 * 1000) / 1000;
  fs.utimesSync(file, old, old);
  const claim = claimHeld(file);
  assert.ok(claim && fs.statSync(claim).mtimeMs > Date.now() - 60_000);
  sweepDurable({ env, limit: HELD_MAX });
  assert.ok(fs.existsSync(claim), "a live claim is not swept");
});

test("two flushers never send one held write twice, and one run sends at most RESEND_MAX", async () => {
  const { env } = home();
  for (let i = 0; i < RESEND_MAX + 2; i++) {
    holdWrite(
      "observe.record",
      { ...OBSERVATION, content: `call ${i}` },
      { serverUrl: SERVER, token: TOKEN, env, now: i },
    );
  }
  const sent = [];
  const post = async (_op, body) => {
    sent.push(body.content);
    await new Promise((r) => setTimeout(r, 20));
    return OK;
  };
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true, now: 60_000 };
  const [a, b] = await Promise.all([resendHeld(post, opts), resendHeld(post, opts)]);
  assert.equal(a.sent + b.sent, sent.length);
  assert.equal(new Set(sent).size, sent.length, "each went once");
  assert.ok(sent.length <= 2 * RESEND_MAX && sent.includes("call 0"));
});

test("a held write of a session now off the record, or held a week ago, is dropped unsent", async () => {
  const { env } = home();
  writeDurable(durablePath("sessions", "s-off", { env }), {
    ...newRecord({ session_id: "s-off" }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  const now = Date.now();
  assert.equal(heldMayGo({ session: "s-off", held_ms: now }, { now, env }), false);
  assert.equal(heldMayGo({ session: "s-on", held_ms: now }, { now, env }), true);
  assert.equal(heldMayGo({ session: "", held_ms: now - 8 * 24 * 3600 * 1000 }, { now, env }), false);
  holdWrite("observe.record", OBSERVATION, { derivation: cites("s-off"), serverUrl: SERVER, token: TOKEN, env, now });
  let posts = 0;
  const post = async () => (posts++, OK);
  const counts = await resendHeld(post, { serverUrl: SERVER, token: TOKEN, env, now: now + 30_000 });
  assert.deepEqual([counts, posts, heldFiles(env)], [{ sent: 0, held: 0, dropped: 1 }, 0, []]);
});

test("a held write of a session the session rule flagged is dropped, by the rule of the client that held it", (t) => {
  const { env } = home();
  const now = Date.now();
  const codexSession = `cx-${path.basename(env.HOME)}`;
  const claudeSession = `cc-${path.basename(env.HOME)}`;
  // On Windows the hold names only the session, so it applies to both clients.
  const kept = protectionKept();
  t.after(() => [codexSession, claudeSession].forEach((s) => removeFile(protectionHoldPath(s))));
  assert.equal(Boolean(flagSession("codex", codexSession, { env: {} })), kept);
  assert.equal(Boolean(flagSession("claude-code", claudeSession, { env: {} })), kept);
  const held = (session, client) => ({ session, client, held_ms: now });
  assert.equal(heldMayGo(held(codexSession, "codex"), { now, env }), false);
  assert.equal(heldMayGo(held(codexSession, "claude-code"), { now, env }), kept);
  assert.equal(heldMayGo(held(claudeSession, "claude-code"), { now, env }), false);
  assert.equal(heldMayGo(held(claudeSession, "codex"), { now, env }), kept);
  // The client that held a write is kept with it: a flusher of the other client judges it so.
  const derivation = cites(codexSession);
  holdWrite("observe.record", OBSERVATION, { derivation, client: "codex", serverUrl: SERVER, token: TOKEN, env });
  assert.equal(entries(env)[0].client, "codex");
});

const brief = (n) => ({ org: "acme", namespace: "dev", key: "auto/web/main", text: `window ${n}` });

test("one session's held briefs go one at a time, oldest first, and stop at the first held again", async () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true };
  for (const n of [2, 1]) {
    holdWrite("session.brief_save", brief(n), {
      derivation: cites("s1"),
      serverUrl: SERVER,
      token: TOKEN,
      env,
      now: n,
    });
  }
  // Another session's brief is a queue of its own.
  holdWrite("session.brief_save", brief(9), { derivation: cites("s2"), serverUrl: SERVER, token: TOKEN, env, now: 3 });
  assert.deepEqual(
    dueHeld({ ...opts, now: 60_000 }).map((queue) => queue.map(({ entry }) => entry.body.text)),
    [["window 1", "window 2"], ["window 9"]],
  );
  const sent = [];
  // The first window is held again: the second waits behind it.
  const holding = async (_op, body) => (sent.push(body.text), body.text === "window 1" ? pending() : OK);
  assert.deepEqual(await resendHeld(holding, { ...opts, now: 60_000 }), { sent: 1, held: 1, dropped: 0 });
  assert.deepEqual(sent.sort(), ["window 1", "window 9"]);
  // Due again, both go in order: the second only once the first landed.
  sent.length = 0;
  const slowFirst = async (_op, body) => {
    if (body.text === "window 1") await new Promise((r) => setTimeout(r, 30));
    sent.push(body.text);
    return OK;
  };
  const later = Date.now() + 3_600_000;
  assert.deepEqual(await resendHeld(slowFirst, { ...opts, now: later }), { sent: 2, held: 0, dropped: 0 });
  assert.deepEqual(sent, ["window 1", "window 2"]);
  assert.deepEqual(heldFiles(env), []);
});

test("a queue waits while its oldest write is not due or another flusher sends one of it", () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env };
  const res = pending({ retry_after_s: 7200 });
  holdWrite("session.brief_save", brief(1), { ...opts, derivation: cites("s1"), res, now: 1 });
  holdWrite("session.brief_save", brief(2), { ...opts, derivation: cites("s1"), now: 2 });
  assert.deepEqual(dueHeld({ ...opts, now: 60_000 }), [], "the second is due, the first is not");
  const [first] = dueHeld({ ...opts, now: 7_300_000 })[0];
  assert.ok(claimHeld(first.file));
  assert.deepEqual(dueHeld({ ...opts, now: 7_300_000 }), [], "the first is being sent");
  assert.equal(heldAhead("session.brief_save", "s1", opts), true);
  assert.equal(heldAhead("session.brief_save", "s2", opts), false);
  assert.equal(heldAhead("observe.record", "s1", opts), false);
});

test("a later write of a queue waits out its own wait once the writes before it landed", async () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env };
  const derivation = cites("s1");
  holdWrite("session.brief_save", brief(1), { ...opts, derivation, res: pending(), now: 1 });
  holdWrite("session.brief_save", brief(2), { ...opts, derivation, res: pending({ retry_after_s: 7200 }), now: 2 });
  const sent = [];
  const landing = async (_op, body) => (sent.push(body.text), OK);
  const resend = (now) => resendHeld(landing, { ...opts, now, mayGo: () => true });
  assert.deepEqual(await resend(60_000), { sent: 1, held: 0, dropped: 0 });
  assert.deepEqual(sent, ["window 1"], "the second is not due yet");
  assert.deepEqual(
    entries(env).map(({ body, attempts }) => [body.text, attempts]),
    [["window 2", 0]],
  );
  assert.deepEqual(await resend(7_300_000), { sent: 1, held: 0, dropped: 0 });
  assert.deepEqual(sent, ["window 1", "window 2"]);
  assert.deepEqual(heldFiles(env), []);
});

test("a post of an op its session holds an earlier write of is held behind it, unsent", async () => {
  const { cursor, io } = memoryCursor(40);
  const derivation = cites("s1");
  const job = {
    posts: [{ op: "session.brief_save", body: brief(2), headers: { "x-loom-repo": "r" } }],
    cursorPath: "/c",
    advanceTo: 40,
    rollbackTo: 10,
    derivation,
  };
  let posts = 0;
  const post = async () => (posts++, OK);
  const held = [];
  const out = await runFlushJob(structuredClone(job), {
    post,
    cursor: io,
    hold: (...args) => (held.push(args), true),
    waiting: (op, session) => op === "session.brief_save" && session === "s1",
  });
  assert.equal(posts, 0);
  assert.deepEqual(out.outcomes, ["unknown"]);
  assert.deepEqual(held, [
    ["session.brief_save", brief(2), { headers: { "x-loom-repo": "r" }, derivation, res: null }],
  ]);
  assert.equal(cursor.get("/c"), "40", "its window is never read again");
  // One that cannot be kept goes now.
  await runFlushJob(structuredClone(job), { post, cursor: io, hold: () => false, waiting: () => true });
  assert.equal(posts, 1);
});

test("a held write goes again through the citation of the job that held it, and is kept as that send carried it", async (t) => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env };
  const sid = `held-cited-${process.pid}`;
  t.after(() => removeFile(sessionStatePath("derivation", sid, { ext: ".jsonl" })));
  const derivation = cites(sid);
  // Held after a 503, citing a run the server no longer has a record of.
  const cited = { ...brief(1), derived_from_run: "cc-gone" };
  holdWrite("session.brief_save", cited, { ...opts, derivation, res: pending(), now: 1 });
  // Held behind it unsent, declaring content from outside Loom after the session read another namespace.
  const declared = { ...brief(2), labels: [] };
  holdWrite("session.brief_save", declared, { ...opts, derivation, now: 2 });
  const sent = [];
  const answers = [refusal("derivation_unknown"), OK, refusal("derivation_required"), pending()];
  const post = async (op, body) => (sent.push(body), answers.shift());
  const counts = await resendHeld(post, { ...opts, mayGo: () => true, now: 60_000 });
  assert.deepEqual(counts, { sent: 1, held: 1, dropped: 0 });
  // Each goes once more as its first send's fallback sends it: without the run, without `labels`.
  const { derived_from_run: _run, ...uncited } = cited;
  const { labels: _labels, ...undeclared } = declared;
  assert.deepEqual(sent, [cited, uncited, declared, undeclared]);
  const [kept] = entries(env);
  assert.deepEqual([kept.body, kept.derivation, kept.attempts], [undeclared, derivation, 1]);
});

const WINDOW = {
  org: "acme",
  namespace: "dev",
  agent: "claude-code",
  session_id: "s-review",
  messages: [{ role: "user", content: "Use the staging bucket for fixtures." }],
  proposed: true,
};

test("a memory window the server holds is resent through its citation, and one its reads attribute under review goes once more kept", async () => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env };
  const { cursor, io } = memoryCursor(40);
  const job = {
    posts: [{ op: "memory.set_from_messages", body: WINDOW }],
    cursorPath: "/c",
    advanceTo: 40,
    rollbackTo: 10,
    derivation: cites("s-review"),
  };
  // Nothing is stored yet, so the server marks the window's hold retryable.
  const hold = (op, body, kept) => holdWrite(op, body, { ...kept, ...opts });
  await runFlushJob(structuredClone(job), { post: async () => pending(), cursor: io, hold });
  assert.equal(cursor.get("/c"), "40", "its turns are never read again from the transcript");
  assert.deepEqual(
    entries(env).map(({ op, body, derivation }) => [op, body, derivation]),
    [["memory.set_from_messages", WINDOW, cites("s-review")]],
  );
  // Once the record reads, the reads attribute the window, and a review cannot hold what they drew on.
  const review = { status: 403, body: { detail: { code: "AUTH_INSUFFICIENT", reason: "review_required" } } };
  const sent = [];
  const answers = [review, OK];
  const post = async (op, body) => (sent.push(body), answers.shift());
  assert.deepEqual(await resendHeld(post, { ...opts, mayGo: () => true, now: Date.now() + 31_000 }), {
    sent: 1,
    held: 0,
    dropped: 0,
  });
  const { proposed: _proposed, ...unproposed } = WINDOW;
  assert.deepEqual(sent, [WINDOW, { ...unproposed, per_item_outcome: "kept" }]);
  assert.deepEqual(heldFiles(env), []);
  // A window held for good by reads its run lost is read again from the transcript.
  await runFlushJob(structuredClone(job), { post: async () => pending({ retryable: false }), cursor: io, hold });
  assert.deepEqual([cursor.get("/c"), heldFiles(env)], ["10", []]);
});

test("a flusher starts no resend past its bound", async () => {
  const { env } = home();
  holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env, now: 1 });
  let posts = 0;
  const post = async () => (posts++, OK);
  const opts = { serverUrl: SERVER, token: TOKEN, env, mayGo: () => true, now: 60_000 };
  assert.deepEqual(await resendHeld(post, { ...opts, startBy: Date.now() - 1 }), { sent: 0, held: 0, dropped: 0 });
  assert.equal(posts, 0);
  assert.equal(entries(env).length, 1);
});

test("a resend's fallback that would start past its bound is not sent, and the write is kept as it would have gone", async (t) => {
  const { env } = home();
  const opts = { serverUrl: SERVER, token: TOKEN, env };
  const sid = `held-late-${process.pid}`;
  t.after(() => removeFile(sessionStatePath("derivation", sid, { ext: ".jsonl" })));
  const cited = { ...brief(1), derived_from_run: "cc-gone" };
  holdWrite("session.brief_save", cited, { ...opts, derivation: cites(sid), now: 1 });
  let clock = Date.now();
  t.mock.method(Date, "now", () => clock);
  const startBy = clock + 60_000;
  const sent = [];
  // The first answer, a run the server has no record of, comes once the bound has passed.
  const post = async (op, body) => (sent.push(body), (clock = startBy), refusal("derivation_unknown"));
  const counts = await resendHeld(post, { ...opts, mayGo: () => true, now: 60_000, startBy });
  assert.deepEqual(counts, { sent: 0, held: 1, dropped: 0 });
  assert.deepEqual(sent, [cited]);
  const { derived_from_run: _run, ...uncited } = cited;
  const [kept] = entries(env);
  assert.deepEqual([kept.body, kept.attempts], [uncited, 0]);
  assert.deepEqual(
    heldFiles(env).filter((name) => !name.endsWith(".json")),
    [],
    "the claim is settled, so the queue goes on",
  );
});

test("at most HELD_MAX writes are held, and the durable sweep removes a held write a week old", () => {
  const { env } = home();
  for (let i = 0; i < HELD_MAX; i++) {
    assert.equal(holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env }), true);
  }
  assert.equal(holdWrite("observe.record", OBSERVATION, { serverUrl: SERVER, token: TOKEN, env }), false);
  const old = (Date.now() - 8 * 24 * 3600 * 1000) / 1000;
  for (const name of heldFiles(env)) fs.utimesSync(path.join(heldDir(env), name), old, old);
  sweepDurable({ env, limit: HELD_MAX });
  assert.deepEqual(heldFiles(env), []);
});

/** A fake Loom that answers each op `answer(op)` and records what it got. */
async function fakeLoom(answer) {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = String(req.url).replace("/v1/", "");
      seen.push({ op, body: raw ? JSON.parse(raw) : {}, headers: req.headers });
      const { status, body } = answer(op);
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(body));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return { srv, seen, url: `http://127.0.0.1:${srv.address().port}` };
}

const run = (script, args, env, stdin = "") =>
  new Promise((resolve) => {
    const child = spawn(process.execPath, [script, ...args], { env, stdio: ["pipe", "ignore", "ignore"] });
    child.on("close", resolve);
    child.stdin.end(stdin);
  });

const until = async (cond) => {
  for (let i = 0; i < 100 && !cond(); i++) await new Promise((r) => setTimeout(r, 50));
  return cond();
};

for (const { client, plugin, tool } of HOSTS) {
  test(`${client}: an observation the server holds is kept with its hook call, and the next flusher sends it again unchanged`, async (t) => {
    const { dir, env: homeEnv } = home();
    let holding = true;
    const loom = await fakeLoom((op) => (op === "observe.record" && holding ? pending() : OK));
    t.after(() => {
      loom.srv.closeAllConnections();
      loom.srv.close();
      fs.rmSync(dir, { recursive: true, force: true });
    });
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: loom.url,
      LOOM_API_KEY: TOKEN,
      LOOM_MODE: "memory",
    });
    const call = { session_id: "s1", ...tool, tool_response: "ok" };
    const payload = JSON.stringify({ hook_event_name: "PostToolUse", cwd: dir, ...call });
    await run(hook(plugin, "loom-capture.mjs"), ["PostToolUse", client], env, payload);
    const observed = () => loom.seen.filter((s) => s.op === "observe.record");
    assert.ok(await until(() => entries(homeEnv).length === 1), "the held observation is kept");
    const [entry] = entries(homeEnv);
    // What the transport adds to an automatic call is added again when it goes again.
    const { include_per_item: _added, ...wire } = observed()[0].body;
    assert.deepEqual([entry.op, entry.body, entry.session, entry.client], ["observe.record", wire, "s1", client]);
    const hookCall = {
      "x-loom-hook-name": "loom-capture",
      "x-loom-conversation-id": "s1",
      "x-loom-hook-event": "PostToolUse",
    };
    for (const [name, value] of Object.entries(hookCall)) assert.equal(entry.headers[name], value, name);

    // Due now, and the server reads the record again: the flusher sends it as it was held.
    writeDurable(path.join(heldDir(homeEnv), heldFiles(homeEnv)[0]), { ...entry, next_ms: 0 });
    holding = false;
    const job = path.join(dir, "loom-flush-1700000000000-1.json");
    fs.writeFileSync(job, JSON.stringify({ held: true }), { mode: 0o600 });
    await run(hook(plugin, "loom-flush.mjs"), [job], { ...env, LOOM_CLIENT: client });
    assert.equal(observed().length, 2);
    assert.deepEqual(observed()[1].body, observed()[0].body);
    // It reads as the hook call that made it, not as the flusher.
    for (const [name, value] of Object.entries(hookCall)) assert.equal(observed()[1].headers[name], value, name);
    assert.deepEqual(heldFiles(homeEnv), []);
  });
}
