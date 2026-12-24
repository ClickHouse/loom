import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import {
  ADDED_MAX,
  ASKED_MAX,
  PATHS_MAX,
  READ_CHARS,
  TERMS_MAX,
  askedTopic,
  newTopic,
  pathKeys,
  topicStep,
} from "../lib/topic-shift.mjs";
import { score } from "./topic-score.mjs";

const { sessions } = JSON.parse(fs.readFileSync(new URL("fixtures/topic-shift.json", import.meta.url), "utf8"));
const AUTH = "fix the login timeout in src/auth.py, the session token expires too early";
/** The state of a session that recalled for AUTH and then read `prompts`. */
const after = (...prompts) =>
  prompts.reduce(
    (state, prompt) => topicStep(prompt, state).state,
    askedTopic(topicStep(AUTH, newTopic()).state, { counted: false, now: 1 }),
  );
/** What the gate says of `prompt` after AUTH. */
const why = (prompt, opts, state = after()) => {
  const step = topicStep(prompt, state, opts);
  assert.equal(step.fire, ["cue", "path", "words", "compaction"].includes(step.why), `${step.why}: ${prompt}`);
  return step.why;
};

test("a change of topic is told from a follow-up", () => {
  for (const [prompt, said] of [
    ["Next, let's look at the billing export", "cue"],
    ["Unrelated: billing export drops cents", "cue"],
    ["Next: OAuth token refresh retry", "cue"],
    ["Another issue: the billing export drops cents", "cue"],
    ["Next: also add a test for it", "same_topic"],
    ["use parse_retry_after_header there instead", "same_topic"],
    ["add a test for the clock skew case with a frozen timer", "same_topic"],
    ["fix src/billing/export.py totals rounding", "path"],
    ["fix src/auth.py totals rounding", "same_topic"],
    // Opened with, a file answers what was said before.
    ["src/billing/export.py drops cents on refunds", "same_topic"],
    ["`src/billing/export.py` drops cents on refunds", "same_topic"],
    // No file: a pair, a branch, a route, a script, a library.
    ["handle read/write timeouts with exponential backoff", "same_topic"],
    ["rebase onto origin/main and squash commits", "same_topic"],
    ["GET /api/orders returns duplicate shipments", "same_topic"],
    ["port ./gradlew wrapper tasks to Next.js", "same_topic"],
    // Rule `words` reads English alone.
    ["Jetzt sollte der Export die Rechnungen als Datei ausgeben und archivieren", "same_topic"],
    ["", "same_topic"],
  ]) {
    assert.equal(why(prompt), said, prompt);
  }
});

test("rule `words` waits for two prompts after a recall", () => {
  const prompt = "Customers want to download the monthly invoice as a spreadsheet with their logo";
  assert.equal(why(prompt), "too_soon");
  assert.equal(why(prompt, {}, after("yes, do that")), "too_soon");
  assert.equal(why(prompt, {}, after("yes, do that", "run the tests")), "words");
});

test("a file the session read or edited is no new topic, whichever way it is named", () => {
  const seenPaths = () => pathKeys("/w/src/billing/export.py");
  const names = ["src/billing/export.py", "billing/export.py", "export.py", "/w/src/billing/export.py"];
  for (const named of [...names, "/billing/export.py", "@billing/export.py"]) {
    assert.equal(why(`fix ${named} totals rounding`), "path", named);
    assert.equal(why(`fix ${named} totals rounding`, { seenPaths }), "same_topic", named);
  }
  assert.equal(why("fix src/reports/export.py totals rounding", { seenPaths }), "path");
  // A folder's own `@` is not told from the one of a mention.
  const seenTypes = { seenPaths: () => pathKeys("/w/src/@types/global.d.ts") };
  for (const named of ["@types/global.d.ts", "@@types/global.d.ts", "@src/@types/global.d.ts"]) {
    assert.equal(why(`fix ${named} totals rounding`, seenTypes), "same_topic", named);
  }
  topicStep("no file is named here", newTopic(), { seenPaths: () => assert.fail("asked for a prompt with no file") });
});

test("pasted text is not read as the person's words", () => {
  const output = "  File src/other/worker.py raised ConnectionPoolExhausted while the scheduler drained partitions";
  for (const paste of [
    `\`\`\`\n${output}\n\`\`\``,
    `\`\`\`\n${output}`,
    `> ${output}`,
    `FAILED tests/test_pool.py\n${output}`,
    `src/other/worker.py:12: warning\n${output}`,
    '  File "src/other/worker.py", line 12, in drain\n    raise ConnectionPoolExhausted(partition)',
    "    at moveToDlq (/w/src/queue/dlq.ts:19:31)",
    "    at async file:///w/src/queue/dlq.ts:19:31",
    "    at async Queue.drain [as onTick] (/w/src/queue/dlq.ts:19:31)",
    "    at Socket.afterConnect (/w/src/queue/dlq.ts:19:31) {\n  code: 'ECONNREFUSED'",
    "    at Invoice.get total [as total] (/w/src/billing/invoice.ts:42:11)",
    "    at JSON.parse (<anonymous>)",
    "\tat com.acme.billing.InvoiceService.create(InvoiceService.java:42)",
    "\tat com.acme.billing.InvoiceService.create(InvoiceService.java:42) ~[classes/:na]",
    "\tat java.base/java.lang.Object.wait(Native Method)",
    "\tat com.acme.billing.InvoiceTest.charges the customer twice(InvoiceTest.kt:42)",
    "   at Shop.Cart.Remove(Item item) in C:\\w\\Cart.cs:line 77",
    "   at Shop.Cart.Remove(Item item)",
    "  at Shop.Cart.Remove (Item item) [0x00012] in /w/Cart.cs:77 ",
    "  at Shop.Cart.Remove (Item item) <0x40b0e1d0 + 0x0001f> in <filename unknown>:0 ",
    "3 failed, 12 passed in 1.2s",
  ]) {
    assert.deepEqual(topicStep(`still failing\n${paste}`, newTopic()).state.terms.length, 0, paste);
  }
  // Output ends at an empty line.
  assert.equal(topicStep(`ERROR: disk full\n\nrotate the archive`, newTopic()).state.terms.length, 2);
  // A sentence that opens as output does is typed.
  for (const said of [
    "at most two lines, then an ellipsis",
    "at startup the scheduler drains partitions twice, see src/scheduler/boot.py:88",
    "at startup the scheduler drains partitions twice (src/scheduler/boot.py:88)",
    "3 failed payments were charged twice",
  ]) {
    assert.notDeepEqual(topicStep(said, newTopic()).state.terms, [], said);
  }
});

test("the caps end the recalls, and a compaction brings one whatever they say", () => {
  const cue = "Unrelated: billing export drops cents";
  const state = after();
  assert.equal(why(cue, {}, { ...state, added: ADDED_MAX }), "limit");
  assert.equal(why(cue, {}, { ...state, asked: ASKED_MAX }), "asked");
  assert.equal(why("yes, do that", {}, { ...state, added: ADDED_MAX, asked: ASKED_MAX }), "same_topic");
  assert.equal(why("yes, do that", { fresh: true }, { ...state, added: ADDED_MAX, asked: ASKED_MAX }), "compaction");
  assert.deepEqual([state.asked, askedTopic(state, { counted: true, now: 7 }).asked], [0, 1]);
});

test("a function word and a word of every coding prompt are no terms, in any form", () => {
  for (const word of ["Does", "this", "FILES", "classes", "dependencies", "branches", "responses", "fixes", "values"]) {
    assert.deepEqual(topicStep(word, newTopic()).state.terms, [], word);
  }
});

test("the state keeps the newest terms and paths, as hashes", () => {
  let state = newTopic();
  for (let i = 0; i < 60; i++) {
    const letters = [...String(i).padStart(2, "0")].map((digit) => "abcdefghij"[digit]).join("");
    const words = [..."klmnopqrst"].map((c) => `${c}zz${letters}`);
    state = topicStep(`${words.join(" ")} ${words.map((word) => `${word}/${word}.py`).join(" ")}`, state).state;
  }
  assert.deepEqual([state.terms.length, state.paths.length, state.prompts], [TERMS_MAX, PATHS_MAX, 60]);
  assert.ok(JSON.stringify(state).length < 9 * 1024);
  for (const hash of [...state.terms, ...state.paths]) assert.match(hash, /^[0-9a-f]{8}$/);
  // Named again, the oldest is the newest.
  for (const kind of ["terms", "paths"]) {
    const read = (...prompts) => prompts.reduce((had, prompt) => topicStep(prompt, had).state, newTopic())[kind];
    assert.deepEqual(read("alpha a/a.py", "gamma b/b.py", "alpha a/a.py"), read("gamma b/b.py", "alpha a/a.py"));
  }
});

test("the labelled sessions: enough of each kind, a third of them held out", () => {
  const scored = sessions.flatMap(({ prompts }) => prompts.slice(1));
  const changes = scored.filter(({ shift }) => shift);
  assert.ok(changes.length >= 150 && scored.length - changes.length >= 300);
  assert.equal(sessions.filter((s) => s.held_out).length, sessions.length / 3);
  for (const { id, prompts } of sessions) {
    assert.ok(prompts.length >= 6 && prompts.length <= 15, id);
    assert.ok(prompts.filter(({ shift }) => shift).length <= ADDED_MAX, `${id}: a cap would hide a change`);
  }
});

test("the gate recalls at most changes of topic and at few follow-ups", (t) => {
  const { misses, ...tuned } = score(sessions.filter((s) => !s.held_out));
  assert.ok(tuned.precision >= 0.9 && tuned.recall >= 0.5 && tuned.quiet >= 0.95, JSON.stringify({ tuned, misses }));
  const { misses: _, ...heldOut } = score(sessions.filter((s) => s.held_out));
  t.diagnostic(`held out: ${JSON.stringify(heldOut)}`);
});

test("a prompt of 2,000 characters takes under 5 ms", () => {
  const prompt = "Round the totals in src/billing/export.py and retry each parse_header call. ".repeat(30);
  // Runs that a backtracking expression would read again and again.
  const runs = ["a+", "a/", "a.", "```\n"].map((run) => run.repeat(READ_CHARS / run.length));
  for (const text of [prompt, ...runs, `at frame (${":1) [".repeat(398)}`]) {
    assert.ok(text.length >= READ_CHARS);
    const times = Array.from({ length: 200 }, () => {
      const start = performance.now();
      topicStep(text, newTopic());
      return performance.now() - start;
    }).sort((a, b) => a - b);
    assert.ok(times[100] < 5, `${times[100]} ms: ${text.slice(0, 20)}`);
  }
});
