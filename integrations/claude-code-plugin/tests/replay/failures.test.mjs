// The labelled failed commands of ../fixtures/error-recall.json, replayed through the shipped
// recall hooks (run.mjs): one test for each gate of the failures. What fits a failure is the
// same on every platform, and each of its many sessions starts processes, so one CI job runs
// this file; ../error-recall-hook.test.mjs has the hook itself on each platform.
import "../temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { FAILURES, FAILURE_GATES, failureNumbers, failureTable, hasCloseNote, replayFailures } from "./run.mjs";

const measured = replayFailures();

for (const [gate, faultsIn] of Object.entries(FAILURE_GATES)) {
  test(gate, async () => assert.deepEqual(faultsIn(await measured), []));
}

test("the replay prints what the failures brought", async (t) => {
  const printed = failureTable(failureNumbers(await measured));
  t.diagnostic(printed);
  assert.match(printed, /^failures with a fix that brought it: +\d+ of \d+ \(/m);
});

test("an agent that met fewer than five failures looks up each", () => {
  const [, faultsIn] = Object.entries(FAILURE_GATES).find(([gate]) => gate.startsWith("an agent looks up five"));
  assert.deepEqual(faultsIn({ repeats: { six: { failed: 3, errorRecalls: 3 } } }), []);
  assert.deepEqual(faultsIn({ repeats: { six: { failed: 6, errorRecalls: 6 } } }), ["6 lookups of 6 failures"]);
});

test("the labelled failures are of ten classes, and enough of them have a fix, none, or a wrong note close to them", () => {
  const without = FAILURES.filter(({ fix }) => !fix);
  const assertions = FAILURES.filter((row) => row.class === "assertion");
  assert.equal(new Set(FAILURES.map((row) => row.class)).size, 10);
  assert.ok(FAILURES.length - without.length >= 50, "with a fix");
  assert.ok(without.length >= 100, "without one");
  assert.ok(without.filter(hasCloseNote).length >= 40, "with a wrong note close to them");
  assert.ok(assertions.length >= 15 && assertions.every(({ fix }) => !fix), "plain assertion failures");
  for (const { command, note, shown, fix } of FAILURES) {
    assert.ok(shown === Boolean(fix) && (!fix || note), `${command}: a fix has a note, and is what is shown`);
  }
});
