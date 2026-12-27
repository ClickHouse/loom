// The two spooled writes through the hooks that send them: observe.record
// (hooks/loom-capture.mjs) and cost.record_turns (hooks/loom-usage.mjs). Each
// case runs the hook as the host does, against a stand-in server that commits
// a write on arrival and keeps its answer back when told to, so "the server
// has it" and "the hook got an answer" are told apart. A write that got no
// answer waits in the spool (lib/write-spool.mjs) and a replay sends it again
// with the Idempotency-Key of its first send.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { postFireAndForget } from "../lib/loom-client.mjs";
import { PROTECTION_ENV, SHELL_ROOT_ENV } from "../lib/session-protection.mjs";
import { appendWrite, replayWrites, spoolBacklog, startReplay } from "../lib/write-spool.mjs";
import { assertMode, hostEnv, withEnv } from "./host-env.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const CAPTURE = path.join(root, "hooks", "loom-capture.mjs");
const USAGE = path.join(root, "hooks", "loom-usage.mjs");
const SESSION_START = path.join(root, "hooks", "loom-session-start.mjs");
const REPLAY = path.join(root, "hooks", "loom-write-replay.mjs");
const CLIENT = path.join(root, "lib", "loom-client.mjs");
/** A JWT-shaped token whose one claim is `jti: "t"`. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";
const SESSION = "spool-session-1";
const SPOOL_RE = /^loom-write-spool-[0-9a-f]{12}\.writes\.jsonl$/;
/** How long a hook may still run once the replayed write arrived, its answer kept back. */
const HOLD_MS = 20_000;
/** The request bound and exit grace of a hook here, unless a case sets its own: past HOLD_MS, so that
 *  neither ends a held replay or a hook that waits for one, and inside the replayer's 60 s. */
const BOUND_MS = 45_000;

function sandbox() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-spool-hook-"));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [box.home, box.tmp, box.cwd]) fs.mkdirSync(d);
  execFileSync("git", ["init", "-q"], { cwd: box.cwd });
  box.transcript = path.join(dir, "session.jsonl");
  const rows = [
    { type: "user", uuid: "u1", message: { role: "user", content: "fix the flaky parser test please" } },
    {
      type: "assistant",
      uuid: "a1",
      message: {
        id: "m1",
        model: "claude-test",
        role: "assistant",
        content: [{ type: "text", text: "Fixed." }],
        usage: { input_tokens: 10, output_tokens: 5 },
      },
    },
  ];
  fs.writeFileSync(box.transcript, rows.map((l) => JSON.stringify(l)).join("\n") + "\n");
  return box;
}
const cleanup = (box) => fs.rmSync(box.dir, { recursive: true, force: true });

/** A stand-in Loom. A write with an Idempotency-Key is committed on arrival
 *  (`committed`, by key); the ops in `hold` are then never answered and those
 *  in `drop` lose their connection; a key already committed is answered at
 *  once, as a replay; the write `heldKey` is answered after `release()`;
 *  `status` is what another op answers with; the answer to an op in `cut` ends
 *  after its headers and five bytes of its body. `openMs` of a request is how long
 *  its client waited, from its arrival to the end of its connection. */
async function standIn({ hold = [], drop = [], cut = [], status = {}, port = 0, heldKey = "", answer = {} } = {}) {
  let release;
  const released = new Promise((r) => (release = r));
  const seen = [];
  const committed = new Map();
  const sockets = new Set();
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", async () => {
      const op = String(req.url).replace("/v1/", "");
      const key = req.headers["idempotency-key"];
      let body = null;
      try {
        body = JSON.parse(raw);
      } catch {
        /* not JSON */
      }
      const entry = { op, key, headers: req.headers, body, openMs: 0 };
      const arrived = performance.now();
      res.on("close", () => (entry.openMs = performance.now() - arrived));
      seen.push(entry);
      const replayed = key && committed.has(key);
      if (key && !replayed) committed.set(key, op);
      if (!replayed && hold.includes(op)) return;
      if (!replayed && drop.includes(op)) {
        req.socket.destroy();
        return;
      }
      if (heldKey && key === heldKey) await released;
      res.writeHead(status[op] ?? 200, { "content-type": "application/json" });
      const ok = {
        memory_key: "obs:s1:1",
        replayed: Boolean(replayed),
        recorded: body?.turns?.length ?? 0,
        ...answer,
      };
      const text = JSON.stringify(status[op] >= 400 ? { detail: [{ msg: "bad" }] } : ok);
      if (cut.includes(op)) res.write(text.slice(0, 5), () => req.socket.destroy());
      else res.end(text);
    });
  });
  server.on("connection", (s) => {
    sockets.add(s);
    s.on("close", () => sockets.delete(s));
  });
  await new Promise((r) => server.listen(port, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    seen,
    committed,
    release,
    ofOp: (op) => seen.filter((s) => s.op === op),
    close: () =>
      new Promise((r) => {
        for (const s of sockets) s.destroy();
        server.close(() => r());
      }),
  };
}

/** A URL nothing listens on. */
async function closedUrl() {
  const s = net.createServer();
  await new Promise((r) => s.listen(0, "127.0.0.1", r));
  const { port } = s.address();
  await new Promise((r) => s.close(r));
  return `http://127.0.0.1:${port}`;
}

const envOf = (box, url, extra = {}) =>
  hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: TOKEN,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_DEBUG: "on",
    LOOM_HOOK_TIMEOUT_MS: String(BOUND_MS),
    ...extra,
  });

/** Run `script` with `args`, `stdin` on its input; {code, stdout, stderr}. */
function run(script, args, env, stdin, cwd = os.tmpdir()) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [script, ...args], { env, cwd });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(stdin);
  });
}

const toolCall = (box, extra = {}) =>
  JSON.stringify({
    hook_event_name: "PostToolUse",
    session_id: SESSION,
    transcript_path: box.transcript,
    cwd: box.cwd,
    tool_name: "Bash",
    tool_input: { command: "npm test" },
    tool_response: { stdout: "ok" },
    ...extra,
  });
const capture = (box, url, extra, payload = toolCall(box)) =>
  run(CAPTURE, ["PostToolUse"], envOf(box, url, extra), payload);
const stop = (box, url, extra) =>
  run(
    USAGE,
    [],
    envOf(box, url, extra),
    JSON.stringify({ hook_event_name: "Stop", session_id: SESSION, transcript_path: box.transcript, cwd: box.cwd }),
  );

/** The spooled lines under `box`, parsed. */
const spooled = (box) =>
  fs
    .readdirSync(box.tmp)
    .filter((f) => SPOOL_RE.test(f))
    .flatMap((f) =>
      fs
        .readFileSync(path.join(box.tmp, f), "utf8")
        .split("\n")
        .filter(Boolean)
        .map((l) => JSON.parse(l)),
    );
const spooledOps = (box) => spooled(box).map((l) => l.op);
const spoolFiles = (box) => fs.readdirSync(box.tmp).filter((f) => SPOOL_RE.test(f));
async function until(pred, ms = 5000) {
  const end = Date.now() + ms;
  while (Date.now() < end && !pred()) await new Promise((r) => setTimeout(r, 20));
  return pred();
}
/** Whether `hook`, a running hook, exits while `loom` keeps back the answer to
 *  the write `key` that its replayer posts; false once HOLD_MS passed since that
 *  write arrived. In every case the answer is released and the hook has exited. */
async function exitsUnanswered(hook, loom, key) {
  const done = new AbortController();
  const { signal } = done;
  const overdue = async () => {
    while (!loom.seen.some((x) => x.key === key)) await sleep(20, undefined, { signal });
    return sleep(HOLD_MS, false, { signal });
  };
  try {
    return await Promise.race([hook.then(() => true), overdue()]);
  } finally {
    done.abort();
    loom.release();
    await hook;
  }
}
/** Replay `box`'s spool in this process against `url`, as the replayer will. */
const replay = (box, url) =>
  withEnv(hostEnv({ HOME: box.home, TMPDIR: box.tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }), () =>
    replayWrites({ tmp: box.tmp }),
  );

test("a refused connection spools the observation, silently, with its headers and no bearer", async () => {
  const box = sandbox();
  try {
    const url = await closedUrl();
    const r = await capture(box, url);
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    const lines = spooled(box);
    assert.deepEqual(spooledOps(box), ["observe.record"]);
    const [line] = lines;
    assert.match(line.key, /^[0-9a-f-]{36}$/);
    assert.equal(line.srv, url);
    assert.equal(line.tid, "t");
    assert.equal(line.session_id, SESSION);
    assert.deepEqual([line.client, line.root], ["claude-code", ""]);
    assert.equal(line.body.session_id, SESSION);
    assert.equal(line.body.tool_name, "Bash");
    assert.equal(line.headers["Idempotency-Key"], line.key);
    assert.equal(line.headers["x-loom-hook-name"], "loom-capture");
    assert.match(line.headers["x-request-id"], /^loomhook-/);
    const text = JSON.stringify(line);
    assert.ok(!text.includes(TOKEN) && !/authorization/i.test(text));
    assertMode(path.join(box.tmp, spoolFiles(box)[0]), 0o600);
  } finally {
    cleanup(box);
  }
});

test("a write the server committed but never answered is spooled, and its replay reuses the key and stores nothing twice", async () => {
  const box = sandbox();
  const loom = await standIn({ drop: ["observe.record"] });
  try {
    const r = await capture(box, loom.url);
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    assert.equal(loom.ofOp("observe.record").length, 1);
    const [first] = loom.ofOp("observe.record");
    assert.ok(first.key, "the first send carries an Idempotency-Key");
    assert.equal(first.headers.authorization, `Bearer ${TOKEN}`);
    assert.equal(loom.committed.size, 1);
    const [line] = spooled(box);
    assert.equal(line.key, first.key);
    // The replay: the same key and the saved attribution headers, a fresh bearer.
    const out = await replay(box, loom.url);
    assert.equal(out.sent, 1);
    const again = loom.ofOp("observe.record");
    assert.equal(again.length, 2);
    assert.equal(again[1].key, first.key);
    assert.equal(again[1].headers["x-loom-hook-name"], "loom-capture");
    assert.equal(again[1].headers["x-request-id"], first.headers["x-request-id"]);
    assert.equal(again[1].headers.authorization, `Bearer ${TOKEN}`);
    assert.deepEqual(again[1].body, first.body);
    assert.equal(loom.committed.size, 1, "one stored row");
    assert.deepEqual(spoolFiles(box), []);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("an answered write leaves no spool: a 2xx, a 422, a token with no jti", async () => {
  const box = sandbox();
  const loom = await standIn({ status: { "observe.record": 422 } });
  try {
    await capture(box, loom.url);
    assert.ok(await until(() => loom.ofOp("observe.record").length === 1));
    assert.ok(loom.ofOp("observe.record")[0].key);
    await new Promise((r) => setTimeout(r, 100));
    assert.deepEqual(spoolFiles(box), []);
    const ok = await standIn();
    try {
      await capture(box, ok.url);
      assert.ok(await until(() => ok.ofOp("observe.record").length === 1));
      assert.deepEqual(spoolFiles(box), []);
    } finally {
      await ok.close();
    }
    // No jti: no spool, and no key to reuse.
    const down = await closedUrl();
    await capture(box, down, { LOOM_API_KEY: "opaque-token" });
    assert.deepEqual(spoolFiles(box), []);
    const plain = await standIn();
    try {
      await capture(box, plain.url, { LOOM_API_KEY: "opaque-token" });
      assert.ok(await until(() => plain.ofOp("observe.record").length === 1));
      assert.equal(plain.ofOp("observe.record")[0].key, undefined);
    } finally {
      await plain.close();
    }
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a session off the record sends nothing and spools nothing", async () => {
  const box = sandbox();
  const down = await closedUrl();
  try {
    const r = await capture(box, down, {}, toolCall(box, { loom_off_record: true }));
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    assert.deepEqual(spoolFiles(box), []);
    const loom = await standIn();
    try {
      await capture(box, loom.url, {}, toolCall(box, { loom_off_record: true }));
      await new Promise((r2) => setTimeout(r2, 200));
      assert.deepEqual(loom.ofOp("observe.record"), []);
    } finally {
      await loom.close();
    }
  } finally {
    cleanup(box);
  }
});

test("the transport: only the two ops spool; a send the off-record gate holds is not kept", async () => {
  const box = sandbox();
  const loom = await standIn();
  const down = await closedUrl();
  try {
    const vars = hostEnv({ HOME: box.home, TMPDIR: box.tmp, LOOM_API_KEY: TOKEN, LOOM_AUTO_SIGNUP: "off" });
    await withEnv({ ...vars, LOOM_BASE_URL: down }, async () => {
      postFireAndForget("working_memory.set", { org: "o", namespace: "n", content: "x", session_id: SESSION });
      postFireAndForget("run.progress", { org: "o", namespace: "n", session_id: SESSION });
      await new Promise((r) => setTimeout(r, 200));
      assert.deepEqual(spoolFiles(box), []);
      // The gate holds an observation of a session off the record: nothing leaves, nothing is kept.
      await withEnv({ LOOM_GATE_OFF: "1" }, async () => {
        postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: SESSION });
        postFireAndForget("cost.record_turns", { org: "o", namespace: "n", session_id: SESSION, turns: [] });
        await new Promise((r) => setTimeout(r, 200));
      });
      assert.deepEqual(spoolFiles(box), []);
      // Open, the same call is kept.
      postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: SESSION });
      assert.ok(await until(() => spoolFiles(box).length === 1));
    });
    await withEnv({ ...vars, LOOM_BASE_URL: loom.url }, async () => {
      postFireAndForget("working_memory.set", { org: "o", namespace: "n", content: "x", session_id: SESSION });
      assert.ok(await until(() => loom.ofOp("working_memory.set").length === 1));
      assert.equal(loom.ofOp("working_memory.set")[0].key, undefined);
    });
    assert.deepEqual(spooledOps(box), ["observe.record"]);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a spooled send resolves to the request's answer, after the line is settled", async () => {
  const box = sandbox();
  const loom = await standIn({ status: { "observe.record": 422 } });
  const down = await closedUrl();
  const send = () => postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: SESSION });
  try {
    const vars = hostEnv({ HOME: box.home, TMPDIR: box.tmp, LOOM_API_KEY: TOKEN, LOOM_AUTO_SIGNUP: "off" });
    await withEnv({ ...vars, LOOM_BASE_URL: loom.url }, async () => {
      assert.equal((await send()).status, 422);
      assert.deepEqual(spoolFiles(box), []);
    });
    await withEnv({ ...vars, LOOM_BASE_URL: down }, async () => {
      assert.equal((await send()).status, 0);
      assert.deepEqual(spooledOps(box), ["observe.record"]);
    });
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a request still in flight when the process exits is spooled by its exit", async () => {
  const box = sandbox();
  const loom = await standIn({ hold: ["observe.record"] });
  try {
    const script = path.join(box.dir, "exit-race.mjs");
    const go = path.join(box.dir, "go");
    fs.writeFileSync(
      script,
      `import fs from "node:fs";
import { postFireAndForget } from ${JSON.stringify(new URL(`file://${CLIENT}`).href)};
postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: "exit-race", text: "t" }, {});
// The host's hook exits with the request in flight: once the server has it.
setInterval(() => fs.existsSync(${JSON.stringify(go)}) && process.exit(0), 10);
`,
    );
    const exited = run(script, [], envOf(box, loom.url), "");
    const arrived = await until(() => loom.ofOp("observe.record").length === 1, 10000);
    fs.writeFileSync(go, "");
    const r = await exited;
    assert.equal(r.code, 0, r.stderr);
    assert.ok(arrived, "the request never arrived");
    const [line] = spooled(box);
    assert.equal(line.op, "observe.record");
    assert.equal(line.session_id, "exit-race");
    assert.equal(line.key, loom.ofOp("observe.record")[0].key);
    assert.equal(spooled(box).length, 1);
    assert.equal(spoolBacklog({ tmp: box.tmp }).events, 1);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a process that sends no spooled op adds no exit listener", async () => {
  const box = sandbox();
  try {
    const script = path.join(box.dir, "listeners.mjs");
    fs.writeFileSync(
      script,
      `import { postFireAndForget } from ${JSON.stringify(new URL(`file://${CLIENT}`).href)};
const before = process.listenerCount("exit");
postFireAndForget("working_memory.set", { org: "o", namespace: "n", content: "x" }, {});
const other = process.listenerCount("exit");
postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: "s" }, {});
postFireAndForget("observe.record", { org: "o", namespace: "n", session_id: "s" }, {});
console.log(JSON.stringify([before, other, process.listenerCount("exit")]));
setTimeout(() => process.exit(0), 50);
`,
    );
    const down = await closedUrl();
    const r = await run(script, [], envOf(box, down), "");
    const [before, other, after] = JSON.parse(r.stdout);
    assert.equal(other, before);
    assert.equal(after, before + 1);
  } finally {
    cleanup(box);
  }
});

test("cost.record_turns through the usage hook is spooled with its session, and replays", async () => {
  const box = sandbox();
  // The server the hook meant is down, then up again on its address.
  const gone = await standIn();
  const { url } = gone;
  await gone.close();
  try {
    const r = await stop(box, url);
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    const [line] = spooled(box);
    assert.equal(line.op, "cost.record_turns");
    assert.equal(line.srv, url);
    assert.equal(line.session_id, SESSION);
    assert.equal(line.body.session_id, SESSION);
    assert.equal(line.body.turns.length, 1);
    assert.equal(line.headers["x-loom-hook-name"], "loom-usage");
    assert.ok(!JSON.stringify(line).includes(TOKEN));
    const loom = await standIn({ port: Number(new URL(url).port) });
    try {
      const out = await replay(box, loom.url);
      assert.equal(out.sent, 1);
      assert.equal(out.off_record, 0);
      const [got] = loom.ofOp("cost.record_turns");
      assert.equal(got.key, line.key);
      assert.equal(got.body.session_id, SESSION);
      assert.deepEqual(spoolFiles(box), []);
    } finally {
      await loom.close();
    }
  } finally {
    cleanup(box);
  }
});

test("cost.record_turns that times out keeps its 1.5 s bound and is spooled", async () => {
  const box = sandbox();
  const loom = await standIn({ hold: ["cost.record_turns"] });
  try {
    const r = await stop(box, loom.url, { LOOM_HOOK_TIMEOUT_MS: "8000", LOOM_HOOK_EXIT_MS: "8000" });
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    // How long the hook left its request open, without the time the hook took to start and to exit.
    assert.ok(await until(() => loom.ofOp("cost.record_turns")[0]?.openMs > 0));
    const [sent] = loom.ofOp("cost.record_turns");
    assert.ok(sent.openMs < 5000, `closed after ${sent.openMs} ms, not at the 1500 ms bound`);
    const [line] = spooled(box);
    assert.equal(line.op, "cost.record_turns");
    assert.equal(line.key, sent.key);
    assert.equal(loom.committed.size, 1);
    const out = await replay(box, loom.url);
    assert.equal(out.sent, 1);
    assert.equal(loom.committed.size, 1);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

const REPLAY_JOB_RE = /^loom-write-replay-\d+-\d+\.json$/;
const claims = (box) =>
  fs.readdirSync(box.tmp).filter((f) => /^loom-write-spool-claim-[0-9a-f]{12}\.writes\.jsonl$/.test(f));
const replayers = (box) => fs.readdirSync(box.tmp).filter((f) => REPLAY_JOB_RE.test(f));
/** Spool a write of the box's session for `url` as a failed send left it. */
const spoolWrite = (box, url, fields = {}) =>
  withEnv(hostEnv({ HOME: box.home, TMPDIR: box.tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }), () =>
    appendWrite(
      {
        srv: url,
        tid: "t",
        op: "observe.record",
        key: "00000000-0000-4000-8000-000000000001",
        session_id: SESSION,
        client: "claude-code",
        headers: { "x-request-id": "loomhook-1" },
        body: { org: "o", namespace: "n", session_id: SESSION, text: "waited" },
        ...fields,
      },
      { tmp: box.tmp },
    ),
  );

test("startReplay: nothing waiting starts nothing; a waiting spool starts one replayer a minute", () => {
  const box = sandbox();
  try {
    const url = "http://127.0.0.1:9";
    const starts = [];
    const spawn = (argv, text, opts) => {
      starts.push({ argv, text, opts });
      return true;
    };
    const vars = hostEnv({
      HOME: box.home,
      TMPDIR: box.tmp,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: TOKEN,
      LOOM_GATE_OFF: "1",
      [PROTECTION_ENV]: "a",
      [SHELL_ROOT_ENV]: "b",
    });
    withEnv(vars, () => {
      const now = Date.now();
      assert.equal(startReplay({ tmp: box.tmp, now, spawn }), false);
      assert.deepEqual(
        fs.readdirSync(box.tmp).filter((f) => f.startsWith("loom-write")),
        [],
      );
      assert.equal(spoolWrite(box, url), true);
      // The spool of another server is not this one's.
      assert.equal(startReplay({ tmp: box.tmp, now, spawn, srv: "http://other.example", tid: "t" }), false);
      assert.equal(startReplay({ tmp: box.tmp, now, spawn }), true);
      assert.equal(starts.length, 1);
      assert.match(starts[0].argv[0], /hooks[\\/]loom-write-replay\.mjs$/);
      assert.equal(starts[0].opts.kind, "write-replay");
      assert.equal(starts[0].opts.tmp, box.tmp);
      for (const name of ["LOOM_GATE_OFF", PROTECTION_ENV, SHELL_ROOT_ENV])
        assert.equal(name in starts[0].opts.env, false, `the replayer checks each session itself: ${name}`);
      assert.equal(starts[0].opts.env.LOOM_API_KEY, TOKEN);
      assert.equal(starts[0].opts.env.LOOM_HOOK_TIMEOUT_MS, "15000", "a slow server gets longer than a hook gives it");
      // Within the minute, from this hook or another: no second start.
      assert.equal(startReplay({ tmp: box.tmp, now: now + 59_000, spawn }), false);
      assert.equal(startReplay({ tmp: box.tmp, now: now + 59_000, spawn, srv: url, tid: "t" }), false);
      assert.equal(starts.length, 1);
      assert.equal(startReplay({ tmp: box.tmp, now: now + 61_000, spawn }), true);
      assert.equal(starts.length, 2);
      // A spawn that fails is a start that did not happen, never a throw.
      assert.equal(
        startReplay({
          tmp: box.tmp,
          now: now + 200_000,
          spawn: () => {
            throw new Error("x");
          },
        }),
        false,
      );
    });
    // A longer bound of the person's own stays.
    withEnv({ ...vars, LOOM_HOOK_TIMEOUT_MS: "20000" }, () =>
      startReplay({ tmp: box.tmp, now: Date.now() + 400_000, spawn }),
    );
    assert.equal(starts.at(-1).opts.env.LOOM_HOOK_TIMEOUT_MS, "20000");
    // A token with no jti has no spool to replay.
    withEnv({ ...vars, LOOM_API_KEY: "opaque" }, () => assert.equal(startReplay({ tmp: box.tmp, spawn }), false));
  } finally {
    cleanup(box);
  }
});

test("a 2xx after an outage starts a detached replayer: the earlier write arrives once, under its key, and the hook does not wait", async () => {
  const box = sandbox();
  const first = await standIn();
  const { url } = first;
  const port = Number(new URL(url).port);
  await first.close();
  try {
    // The outage: the hook's observation is spooled.
    await capture(box, url);
    const [waiting] = spooled(box);
    assert.equal(waiting.op, "observe.record");
    // The server is back; it answers the replayed write once the hook has exited.
    const loom = await standIn({ port, heldKey: waiting.key });
    try {
      const hook = capture(box, url, {}, toolCall(box, { tool_input: { command: "npm run lint" } }));
      assert.ok(await exitsUnanswered(hook, loom, waiting.key), "the hook waited for the replay's answer");
      const r = await hook;
      assert.deepEqual([r.code, r.stdout], [0, ""]);
      assert.ok(await until(() => loom.seen.some((x) => x.key === waiting.key), 10000), "the replayer never posted");
      const replayed = loom.seen.find((x) => x.key === waiting.key);
      assert.ok(
        await until(
          () => spoolFiles(box).length === 0 && replayers(box).length === 0 && claims(box).length === 0,
          10000,
        ),
      );
      assert.equal(loom.seen.filter((x) => x.key === waiting.key).length, 1, "once, under its original key");
      assert.equal(loom.ofOp("observe.record").length, 2);
      assert.equal(replayed.headers["x-request-id"], waiting.headers["x-request-id"]);
      assert.equal(replayed.headers["x-loom-hook-name"], "loom-capture");
      // The marker: a write that waits again within the minute is not replayed by the next 2xx.
      assert.equal(spoolWrite(box, url, { key: "00000000-0000-4000-8000-000000000002" }), true);
      // A start writes the marker before the hook exits, so an unchanged marker is no start.
      const [name] = fs.readdirSync(box.tmp).filter((f) => f.startsWith("loom-write-spool-replayed-"));
      const marker = () => fs.readFileSync(path.join(box.tmp, name), "utf8");
      const before = marker();
      await capture(box, url, {}, toolCall(box, { tool_input: { command: "npm run build" } }));
      assert.equal(loom.ofOp("observe.record").length, 3);
      assert.equal(marker(), before);
      assert.equal(spooled(box).length, 1);
      assert.ok(!loom.seen.some((x) => x.key === "00000000-0000-4000-8000-000000000002"));
      assert.deepEqual(replayers(box), []);
    } finally {
      await loom.close();
    }
  } finally {
    cleanup(box);
  }
});

test("a usage write answered 200 starts a replayer only when the server recorded it", async () => {
  for (const recorded of [0, 1]) {
    const box = sandbox();
    const key = "00000000-0000-4000-8000-000000000001";
    const loom = await standIn({ answer: { recorded } });
    try {
      assert.equal(spoolWrite(box, loom.url, { key }), true);
      await stop(box, loom.url);
      assert.ok(loom.ofOp("cost.record_turns").length, "the hook posted its usage");
      // A start writes the marker before the hook exits.
      const markers = fs.readdirSync(box.tmp).filter((f) => f.startsWith("loom-write-spool-replayed-"));
      assert.equal(markers.length, recorded, `recorded: ${recorded}`);
      if (!recorded) {
        assert.deepEqual([replayers(box), spoolFiles(box).length], [[], 1]);
        continue;
      }
      // The replayer removes its job file before it claims the spool: the write's
      // arrival says that it ran.
      assert.ok(await until(() => loom.seen.some((x) => x.key === key), 10000), "the replayer never posted");
      assert.ok(await until(() => spoolFiles(box).length === 0 && claims(box).length === 0, 10000));
    } finally {
      await loom.close();
      cleanup(box);
    }
  }
});

test("a write whose 200 is cut off is spooled under its key, and starts no replayer", async () => {
  for (const [op, hook] of [
    ["cost.record_turns", stop],
    ["observe.record", capture],
  ]) {
    const box = sandbox();
    const loom = await standIn({ cut: [op] });
    try {
      await hook(box, loom.url);
      const [sent] = loom.ofOp(op);
      assert.ok(sent, `the hook posted its ${op}`);
      assert.deepEqual(
        spooled(box).map((l) => [l.op, l.key]),
        [[op, sent.key]],
      );
      assert.deepEqual(
        fs.readdirSync(box.tmp).filter((f) => f.startsWith("loom-write-spool-replayed-")),
        [],
      );
    } finally {
      await loom.close();
      cleanup(box);
    }
  }
});

test("replay jobs under Codex leave no hook marker", async () => {
  const box = sandbox();
  const loom = await standIn();
  try {
    for (const n of [1, 2]) {
      const job = path.join(box.tmp, `loom-write-replay-${n}-${n}.json`);
      fs.writeFileSync(job, "{}");
      const r = await run(REPLAY, [job], envOf(box, loom.url, { LOOM_CLIENT: "codex" }), "");
      assert.equal(r.code, 0);
      assert.equal(fs.existsSync(job), false);
    }
    assert.equal(fs.existsSync(path.join(box.home, ".loom", "state", "hooks")), false);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("session start starts the replayer and returns without waiting for it", async () => {
  const box = sandbox();
  const key = "00000000-0000-4000-8000-000000000001";
  const loom = await standIn({ heldKey: key });
  try {
    assert.equal(spoolWrite(box, loom.url, { key }), true);
    const hook = run(
      SESSION_START,
      ["SessionStart"],
      envOf(box, loom.url),
      JSON.stringify({ hook_event_name: "SessionStart", session_id: "other-session", cwd: box.cwd, source: "startup" }),
    );
    assert.ok(await exitsUnanswered(hook, loom, key), "session start waited for the replay's answer");
    const r = await hook;
    assert.equal(r.code, 0, r.stderr);
    assert.ok(await until(() => loom.seen.some((x) => x.key === key), 10000), "the replayer never posted");
    assert.ok(
      await until(() => spoolFiles(box).length === 0 && replayers(box).length === 0 && claims(box).length === 0, 10000),
    );
    assert.equal(loom.seen.filter((x) => x.key === key).length, 1);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a server slower than the hook's bound still takes a spooled write from the replayer", async () => {
  const box = sandbox();
  const slow = "00000000-0000-4000-8000-000000000001";
  const loom = await standIn({ heldKey: slow });
  try {
    assert.equal(spoolWrite(box, loom.url), true);
    const r = await run(
      SESSION_START,
      ["SessionStart"],
      envOf(box, loom.url, { LOOM_HOOK_TIMEOUT_MS: "3000" }),
      JSON.stringify({ hook_event_name: "SessionStart", session_id: "other-session", cwd: box.cwd, source: "startup" }),
    );
    assert.equal(r.code, 0, r.stderr);
    assert.ok(await until(() => loom.seen.some((x) => x.key === slow), 10000), "the replayer never posted");
    await sleep(5000);
    loom.release();
    assert.ok(await until(() => claims(box).length === 0, 10000));
    assert.deepEqual(spoolFiles(box), [], "the server took it");
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("session start removes a day-old spool of another token and counts it", async () => {
  const box = sandbox();
  const loom = await standIn();
  try {
    assert.equal(spoolWrite(box, loom.url, { tid: "u", key: "00000000-0000-4000-8000-0000000000aa" }), true);
    const [other] = fs.readdirSync(box.tmp).filter((f) => SPOOL_RE.test(f));
    const old = new Date(Date.now() - 25 * 3600 * 1000);
    // The sweep expires lines by their own ts_ms, so the line is a day old as well as its file.
    const file = path.join(box.tmp, other);
    fs.writeFileSync(file, fs.readFileSync(file, "utf8").replace(/"ts_ms":\d+/, `"ts_ms":${old.getTime()}`));
    fs.utimesSync(file, old, old);
    const r = await run(
      SESSION_START,
      ["SessionStart"],
      envOf(box, loom.url),
      JSON.stringify({ hook_event_name: "SessionStart", session_id: "other-session", cwd: box.cwd, source: "startup" }),
    );
    assert.equal(r.code, 0, r.stderr);
    assert.deepEqual(spoolFiles(box), []);
    assert.equal(spoolBacklog({ tmp: box.tmp }).drops.expired, 1);
    assert.deepEqual(loom.ofOp("observe.record"), []);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("session start with the primer off still expires a day-old spool and replays the current token's", async () => {
  const box = sandbox();
  const loom = await standIn();
  try {
    assert.equal(spoolWrite(box, loom.url, { tid: "u", key: "00000000-0000-4000-8000-0000000000aa" }), true);
    const [other] = fs.readdirSync(box.tmp).filter((f) => SPOOL_RE.test(f));
    const old = new Date(Date.now() - 25 * 3600 * 1000);
    const file = path.join(box.tmp, other);
    fs.writeFileSync(file, fs.readFileSync(file, "utf8").replace(/"ts_ms":\d+/, `"ts_ms":${old.getTime()}`));
    fs.utimesSync(file, old, old);
    assert.equal(spoolWrite(box, loom.url), true);
    const r = await run(
      SESSION_START,
      ["SessionStart"],
      envOf(box, loom.url, { LOOM_INJECT_CONTEXT: "false" }),
      JSON.stringify({ hook_event_name: "SessionStart", session_id: "other-session", cwd: box.cwd, source: "startup" }),
    );
    assert.equal(r.code, 0, r.stderr);
    assert.ok(
      await until(() => loom.seen.some((x) => x.key === "00000000-0000-4000-8000-000000000001"), 10000),
      "the replayer never posted",
    );
    // Cleanup must not race the replayer, which holds its claim until its post is answered.
    assert.ok(
      await until(() => spoolFiles(box).length === 0 && replayers(box).length === 0 && claims(box).length === 0, 10000),
    );
    assert.equal(spoolBacklog({ tmp: box.tmp }).drops.expired, 1);
    assert.equal(loom.seen.filter((x) => x.key === "00000000-0000-4000-8000-0000000000aa").length, 0);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("a line spooled by a hook carries the time its request was sent, not the time it was kept", async () => {
  const box = sandbox();
  const loom = await standIn({ hold: ["observe.record"] });
  try {
    const t0 = Date.now();
    await capture(box, loom.url, { LOOM_HOOK_TIMEOUT_MS: "700", LOOM_HOOK_EXIT_MS: "700", LOOM_TOOLSET: "readonly" });
    const t1 = Date.now();
    const [line] = spooled(box);
    assert.equal(line.headers["x-loom-toolset"], "readonly", "what the send carried, the replay sends again");
    assert.ok(line.ts_ms >= t0 && line.ts_ms < t1 - 500, `sent at +${line.ts_ms - t0} ms of ${t1 - t0}`);
  } finally {
    await loom.close();
    cleanup(box);
  }
});

test("the replayer keeps a usage line while LOOM_USAGE is off and still sends the observation", async () => {
  const box = sandbox();
  const loom = await standIn();
  const observeKey = "00000000-0000-4000-8000-000000000001";
  const usageKey = "00000000-0000-4000-8000-000000000002";
  try {
    assert.equal(spoolWrite(box, loom.url, { op: "observe.record", key: observeKey }), true);
    assert.equal(
      spoolWrite(box, loom.url, {
        op: "cost.record_turns",
        key: usageKey,
        headers: { "x-request-id": "loomhook-2", "x-loom-hook-name": "loom-usage" },
        body: { org: "o", namespace: "n", session_id: SESSION, turns: [] },
      }),
      true,
    );
    const r = await run(REPLAY, [], envOf(box, loom.url, { LOOM_USAGE: "off" }), "");
    assert.deepEqual([r.code, r.stdout], [0, ""]);
    // Observations are still allowed: exactly one post, under its key.
    assert.deepEqual(
      loom.seen.map((x) => [x.op, x.key]),
      [["observe.record", observeKey]],
    );
    // The usage line waits untouched, and nothing was counted as dropped for it.
    assert.deepEqual(
      spooled(box).map((l) => [l.op, l.key]),
      [["cost.record_turns", usageKey]],
    );
    assert.deepEqual(spoolBacklog({ tmp: box.tmp }).drops, {
      evicted: 0,
      expired: 0,
      refused: 0,
      conflict: 0,
      off_record: 0,
    });
  } finally {
    await loom.close();
    cleanup(box);
  }
});
