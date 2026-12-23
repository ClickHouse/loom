// The one gate every hook asks before it reads memory, and the hooks that ask it.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  PAUSE_MS,
  answeredCall,
  mayRecall,
  noRecallAgents,
  noteAdded,
  noteCall,
  noteSilent,
  recallCounts,
  recallHeaders,
  recallLine,
} from "../lib/recall-gate.mjs";
import { appendLog } from "../lib/session-log.mjs";
import { withTmpdir } from "./host-env.mjs";

const ON = { off: false, noRecall: null };
const why = (kind, payload = {}, env = {}, view = ON) => mayRecall({ env, payload, kind, view }).why;

/** Run `fn` with the state files in a directory of its own. */
function inTmp(fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-recall-gate-"));
  try {
    return withTmpdir(tmp, fn);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

test("a hook asks memory unless the mode, the session, the prompt, the option, the agent or a pause says no, in that order", () => {
  const env = { LOOM_MODE: "code", LOOM_PROMPT_CONTEXT: "off", LOOM_NO_RECALL_AGENTS: "all" };
  const view = { off: true, noRecall: { turn: "p1" } };
  const payload = { session_id: "s", hook_event_name: "SubagentStart", agent_id: "a1", agent_type: "verifier" };
  const ask = (now) => mayRecall({ env, payload, kind: "subagent", view, now });
  // Every reason holds at first; each step takes the one just named away.
  inTmp(() => {
    for (const _ of [1, 2]) noteCall("s", { kind: "prompt", answered: false });
    for (const [reason, clear] of [
      ["plane", () => delete env.LOOM_MODE],
      ["off_record", () => (view.off = false)],
      ["no_recall", () => (view.noRecall = null)],
      ["context_off", () => delete env.LOOM_PROMPT_CONTEXT],
      ["agent", () => delete env.LOOM_NO_RECALL_AGENTS],
    ]) {
      assert.deepEqual(ask(), { ok: false, why: reason });
      clear();
    }
    assert.deepEqual(ask(), { ok: false, why: "paused" });
    assert.deepEqual(ask(Date.now() + PAUSE_MS), { ok: true, why: "" });
  });
});

const MINUTE = 60_000;
/** A log of the session `s` in `inTmp`: each event at its minute. */
const logged = (...events) => {
  for (const [minute, event] of events) appendLog("recall-gate", "s", { t: minute * MINUTE, ...event });
};
const MISS = { e: "call", k: "prompt", a: 0 };
const ANSWER = { e: "call", k: "file", a: 1 };

test("two unanswered calls pause every hook for ten minutes", () => {
  const payload = { session_id: "s", source: "compact" };
  const paused = (minute) =>
    ["start", "prompt", "error", "file", "subagent"].map(
      (kind) => mayRecall({ env: {}, payload, kind, view: ON, now: minute * MINUTE }).why,
    );
  const every = (why) => Array(5).fill(why);
  inTmp(() => {
    // An answer between two misses: they are not in a row.
    logged([1, MISS], [2, ANSWER], [3, MISS]);
    assert.deepEqual(paused(3), every(""));
    // Two hooks that ask side by side: the second one's miss starts no second pause.
    logged([4, MISS], [4, MISS]);
    assert.deepEqual([paused(4), paused(13.9), paused(14)], [every("paused"), every("paused"), every("")]);
    // The next call goes out: one more miss is the next pause.
    logged([15, MISS]);
    assert.deepEqual([paused(24), paused(25)], [every("paused"), every("")]);
    // A call that was out when the pause began is answered: the pause ends there.
    logged([26, MISS], [28, ANSWER], [29, MISS]);
    assert.deepEqual(paused(29), every(""));
    assert.deepEqual(
      recallCounts("s", 30 * MINUTE).pauses,
      [
        [4, 14],
        [15, 25],
        [26, 28],
      ].map((pause) => pause.map((minute) => minute * MINUTE)),
    );
    assert.deepEqual(mayRecall({ env: {}, payload: { session_id: "other" }, kind: "prompt", view: ON }).why, "");
  });
});

test("a refused token and an unsent call are no misses", () => {
  const down = { status: 0, code: "ECONNREFUSED" };
  const unsent = [
    { status: 0, code: "NO_TOKEN" },
    { status: 0, code: "OFF_RECORD" },
  ];
  assert.deepEqual(
    [200, 401, 500].map((status) => answeredCall({ status })),
    [true, true, true],
  );
  assert.deepEqual(
    [down, { status: 0, code: "TIMEOUT" }].map((res) => answeredCall(res)),
    [false, false],
  );
  assert.deepEqual(
    unsent.map((res) => answeredCall(res)),
    [null, null],
  );
  // One hook's requests are one call: answered when any was.
  assert.equal(answeredCall(down, { status: 200 }), true);
  assert.equal(answeredCall(...unsent, down), false);
  assert.equal(answeredCall(), null);
  inTmp(() => {
    for (const res of [...unsent, ...unsent]) noteCall("s", { kind: "prompt", answered: answeredCall(res) });
    assert.deepEqual(recallCounts("s").calls, 0);
    assert.equal(recallLine(recallCounts("s")), "");
  });
});

test("the status sentence", () => {
  const at = (hour, minute) => new Date(2026, 11, 23, hour, minute).getTime();
  const counts = { notes: 0, calls: 1, errors: 0, silent: {}, pauses: [], pausedUntil: 0 };
  const pause = [at(11, 20), at(11, 30)];
  for (const [more, line] of [
    [
      { notes: 3, errors: 1, silent: { limit: 1, not_confident: 2, same_topic: 9 }, pauses: [pause] },
      "Recall this session: 3 notes added, 1 error looked up, 12 prompts silent (9 on the same topic, " +
        "2 not confident, 1 past the limit), paused 11:20 to 11:30 (server did not answer).",
    ],
    [{}, "Recall this session: 0 notes added."],
    [
      // Reasons of one count keep the table's order.
      { notes: 1, errors: 2, silent: { no_answer: 1, paused: 1, nothing_new: 1 } },
      "Recall this session: 1 note added, 2 errors looked up, 3 prompts silent (1 with nothing new to add, " +
        "1 during a pause, 1 without a usable answer).",
    ],
    [
      { notes: 1, silent: { no_task: 1 }, pauses: [[at(9, 5), at(9, 15)], pause] },
      "Recall this session: 1 note added, 1 prompt silent (1 with nothing to look up), " +
        "paused 2 times, last 11:20 to 11:30 (server did not answer).",
    ],
    [
      { pauses: [pause], pausedUntil: pause[1] },
      "Recall this session: 0 notes added, paused until 11:30 (server did not answer).",
    ],
  ]) {
    assert.equal(recallLine({ ...counts, ...more }), line);
  }
  // From the log, as the hooks write it.
  inTmp(() => {
    assert.equal(recallLine(recallCounts("s")), "");
    noteCall("s", { kind: "error", answered: true });
    noteAdded("s", { kind: "error", notes: 2 });
    noteAdded("s", { kind: "file", notes: 0 });
    noteSilent("s", "too_soon");
    noteSilent("s", "");
    assert.equal(
      recallLine(recallCounts("s")),
      "Recall this session: 2 notes added, 1 error looked up, 1 prompt silent (1 too soon after the last recall).",
    );
  });
});

test("a cause is sent when a header can carry it and it holds no secret", () => {
  const cause = (value) => recallHeaders({}, { trigger: "file", cause: value })["x-loom-recall-cause"];
  const long = `${"nested/".repeat(20)}module.py`;
  assert.equal(cause("src/app/main.py"), "src/app/main.py");
  assert.equal(cause(long), long.slice(-80));
  // The end of a cut secret is still one.
  const token = `ghp_${"a1B2".repeat(9)}`;
  for (const none of ["", "src/größe.py", "a\nb.py", token, `${token}/${"d".repeat(60)}.py`]) {
    assert.equal(cause(none), undefined, none);
  }
  assert.deepEqual(recallHeaders({}, { trigger: "prompt", repoIds: ["a", "b"] }), {
    "x-loom-recall-trigger": "prompt",
    "x-loom-repo-ids": "repo:a,repo:b",
  });
});

test("the prompt's context off leaves a file's memory and the primer, and a no-recall prompt leaves the primer", () => {
  const off = { LOOM_PROMPT_CONTEXT: "off" };
  const noRecall = { off: false, noRecall: { turn: "p1" } };
  for (const [kind, contextOff, underNoRecall] of [
    ["start", "", ""],
    ["file", "", "no_recall"],
    ["subagent", "context_off", "no_recall"],
    ["error", "context_off", "no_recall"],
  ]) {
    assert.equal(why(kind, {}, off), contextOff, kind);
    assert.equal(why(kind, {}, {}, noRecall), underNoRecall, kind);
  }
  // A prompt is judged by its own switch line, whatever name the host gives the event.
  for (const kind of ["prompt", "topic"]) {
    assert.equal(why(kind, { prompt: "why does this fail?" }, off), "context_off");
    assert.equal(why(kind, { prompt: "loom: no-recall\nwhy does this fail?" }), "no_recall");
    assert.equal(why(kind, { prompt: "why does this fail?" }), "");
  }
});

test("a subagent is memory-free by its whole type in any case, or by `all`; the main thread never is", () => {
  const listed = { LOOM_NO_RECALL_AGENTS: " Code-Reviewer , my-plugin:reviewer,," };
  const all = { LOOM_NO_RECALL_AGENTS: "all" };
  for (const [payload, named, every] of [
    [{ agent_id: "a1", agent_type: "code-reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "Code-Reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "my-plugin:reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "reviewer" }, "", "agent"],
    [{ agent_id: "a1" }, "", "agent"],
    // A main thread started as an agent type names the type alone.
    [{ agent_type: "code-reviewer" }, "", ""],
    [{}, "", ""],
  ]) {
    assert.equal(why("file", payload, listed), named, JSON.stringify(payload));
    assert.equal(why("file", payload, all), every, JSON.stringify(payload));
  }
  // A subagent's start is one, with an id or without.
  assert.equal(why("subagent", { agent_type: "code-reviewer" }, listed), "agent");
});

test("LOOM_NO_RECALL_AGENTS outranks the option, a blank one does not, and `none` clears it", () => {
  const option = { CLAUDE_PLUGIN_OPTION_NO_RECALL_AGENTS: "Verifier" };
  assert.deepEqual([...noRecallAgents({})], []);
  assert.deepEqual([...noRecallAgents(option)], ["verifier"]);
  assert.deepEqual([...noRecallAgents({ ...option, LOOM_NO_RECALL_AGENTS: " " })], ["verifier"]);
  assert.deepEqual([...noRecallAgents({ ...option, LOOM_NO_RECALL_AGENTS: "a, B" })], ["a", "b"]);
  const cleared = { ...option, LOOM_NO_RECALL_AGENTS: "none" };
  assert.equal(why("subagent", { agent_type: "verifier" }, option), "agent");
  assert.equal(why("subagent", { agent_type: "verifier" }, cleared), "");
});

test("every hook that reads memory asks the gate", () => {
  const READS =
    /"context\.pack"|\b(?:lookupFileContext|askVocabulary|ROW_LINES|savedBriefsLine|userCorrectionsReply|workPointerProvider|offerFor)\b/;
  const UNGATED = [
    // Offers come in code mode too: lib/pr-offer.mjs asks `memoryFree` alone (pr-offer.test.mjs).
    "loom-pr-offer.mjs",
  ];
  const hooks = new URL("../hooks/", import.meta.url);
  const source = (name) => fs.readFileSync(new URL(name, hooks), "utf8");
  const readers = fs.readdirSync(hooks).filter((name) => name.endsWith(".mjs") && READS.test(source(name)));
  assert.ok(readers.length > UNGATED.length, `found only ${readers}; the scan is broken`);
  assert.deepEqual(
    readers.filter((name) => !source(name).includes("mayRecall({")),
    UNGATED,
  );
});
