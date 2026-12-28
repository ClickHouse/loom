// The list of the records a session's agent contexts were shown, and the append-only
// log it is kept in.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { SEEN_CAP } from "../lib/prompt-recall.mjs";
import { appendLog, readLog, restartLog } from "../lib/session-log.mjs";
import { SHOWN_MAX, addShown, clearShown, compactedAt, shown } from "../lib/shown-records.mjs";
import { sessionStatePath, sweepStaleStateFiles } from "../lib/tmp-state.mjs";
import { assertMode, hostEnv, withTmpdir } from "./host-env.mjs";

/** Run `fn(tmp)` with this process's temp directory at a new one. */
async function inTmp(t, fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-shown-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  await withTmpdir(tmp, () => fn(tmp));
}
const logOf = (tmp, session = "s") => sessionStatePath("shown-records", session, { ext: ".jsonl", tmp });
const cites = (n, from = 0) => Array.from({ length: n }, (_, i) => `memory:ns/k${from + i}`);

test("the list holds the last 60 records, each once, and one shown again counts as new", (t) =>
  inTmp(t, () => {
    assert.equal(SHOWN_MAX, SEEN_CAP);
    addShown("s", "", cites(SHOWN_MAX));
    assert.deepEqual(shown("s"), cites(SHOWN_MAX));
    addShown("s", "", ["memory:ns/k0"]);
    addShown("s", "", ["memory:ns/new"]);
    assert.deepEqual(shown("s"), [...cites(SHOWN_MAX - 2, 2), "memory:ns/k0", "memory:ns/new"]);
  }));

test("each agent context has its own list, and `by` reads one kind of recall's", (t) =>
  inTmp(t, () => {
    addShown("s", undefined, ["memory:ns/main"]);
    addShown("s", "a1", ["memory:ns/sub"]);
    addShown("s", "a1", ["memory:ns/other"], { by: "error" });
    assert.deepEqual(shown("s"), ["memory:ns/main"]);
    assert.deepEqual(shown("s", "a1"), ["memory:ns/sub", "memory:ns/other"]);
    assert.deepEqual(shown("s", "a1", { by: "error" }), ["memory:ns/other"]);
    assert.deepEqual(shown("s", "a2"), []);
    assert.deepEqual(shown("other"), []);
  }));

test("a compaction empties every agent's list, and compactedAt says when", (t) =>
  inTmp(t, () => {
    addShown("s", "", ["memory:ns/main"]);
    addShown("s", "a1", ["memory:ns/sub"]);
    assert.equal(compactedAt("s"), 0);
    const before = Date.now();
    clearShown("s");
    const at = compactedAt("s");
    assert.ok(at >= before && at <= Date.now(), String(at));
    assert.deepEqual([shown("s"), shown("s", "a1")], [[], []]);
    addShown("s", "", ["memory:ns/again"]);
    assert.deepEqual(shown("s"), ["memory:ns/again"]);
    assert.equal(compactedAt("s"), at);
  }));

test("nothing new writes no line, and a session without an id keeps nothing", (t) =>
  inTmp(t, (tmp) => {
    addShown("s", "", []);
    for (const none of [undefined, ""]) {
      addShown(none, "", ["memory:ns/k"]);
      clearShown(none);
      assert.deepEqual(shown(none), []);
      assert.equal(compactedAt(none), 0);
    }
    assert.deepEqual(fs.readdirSync(tmp), []);
  }));

test("20 processes that append at once lose nothing", (t) =>
  inTmp(t, async (tmp) => {
    const lib = new URL("../lib/shown-records.mjs", import.meta.url).href;
    // Each waits for the gate, so that their writes meet.
    const script = `import fs from "node:fs";
      import { addShown } from ${JSON.stringify(lib)};
      const [, n, gate] = process.argv;
      process.stdout.write("ready");
      while (!fs.existsSync(gate));
      for (let i = 0; i < 25; i++) addShown("s", "a" + n, ["memory:ns/" + n + "-" + i]);`;
    const gate = path.join(tmp, "go");
    const env = hostEnv({ PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp });
    const children = Array.from({ length: 20 }, (_, n) =>
      spawn(process.execPath, ["--input-type=module", "--eval", script, String(n), gate], { env }),
    );
    const ended = children.map((child) => new Promise((resolve) => child.on("close", resolve)));
    await Promise.all(children.map((child) => new Promise((resolve) => child.stdout.once("data", resolve))));
    fs.writeFileSync(gate, "");
    assert.deepEqual(await Promise.all(ended), Array(20).fill(0));
    for (let n = 0; n < 20; n++) {
      assert.deepEqual(
        shown("s", `a${n}`),
        Array.from({ length: 25 }, (_, i) => `memory:ns/${n}-${i}`),
      );
    }
  }));

test("a line that is no entry is skipped", (t) =>
  inTmp(t, (tmp) => {
    addShown("s", "", ["memory:ns/a"]);
    fs.appendFileSync(logOf(tmp), '{"t":1,"a":"","c":["memory:ns/bro\n7\n[1]\nnull\n{"a":"","c":"memory:ns/b"}\n');
    addShown("s", "", ["memory:ns/c"]);
    assert.deepEqual(shown("s"), ["memory:ns/a", "memory:ns/c"]);
    assert.equal(readLog("shown-records", "s").length, 3, "the objects alone");
  }));

test("the log is private, refuses a link, takes no line past its size, and goes with the stale state", (t) =>
  inTmp(t, (tmp) => {
    assert.equal(appendLog("shown-records", "s", { n: 1 }), true);
    assertMode(logOf(tmp), 0o600);
    assert.equal(appendLog("shown-records", "s", { n: 2 }, { max: 8 }), false);
    assert.deepEqual(readLog("shown-records", "s"), [{ n: 1 }]);
    assert.equal(restartLog("shown-records", "s", { n: 3 }), true);
    assert.deepEqual(readLog("shown-records", "s"), [{ n: 3 }]);
    fs.linkSync(logOf(tmp), path.join(tmp, "other"));
    assert.equal(appendLog("shown-records", "s", { n: 4 }), false);
    assert.equal(restartLog("shown-records", "s", { n: 4 }), false);
    assert.deepEqual(readLog("shown-records", "s"), []);
    fs.rmSync(path.join(tmp, "other"));
    assert.equal(sweepStaleStateFiles({ tmp, maxAgeMs: 0, now: Date.now() + 1000 }), 1);
    assert.deepEqual(fs.readdirSync(tmp), []);
  }));
