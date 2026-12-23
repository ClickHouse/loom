// The shipped recall hooks, replayed over a 20-turn session in every mode and over labelled
// failed commands (replay/run.mjs): one test for each gate of the replay.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { FAILURES, GATES, hasCloseNote, measure, report, table } from "./replay/run.mjs";

const measured = measure();

for (const [gate, faultsIn] of Object.entries(GATES)) {
  test(gate, async () => assert.deepEqual(faultsIn(await measured), []));
}

test("the replay prints what each mode asked and added, and what the failures brought", async (t) => {
  const printed = table(report(await measured));
  t.diagnostic(printed);
  assert.match(printed, /^topic, errors on +\d+ +\d+ +\d+ +\d+ +\d+$/m);
  assert.match(printed, /^failures with a fix that brought it: +\d+ of \d+ \(/m);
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
