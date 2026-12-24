// The recall's labels on usage rows and runs, and the holdout arm (lib/recall-labels.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { holdoutLine, holdoutShare, recallArm, recallLabels } from "../lib/recall-labels.mjs";
import { pluginVersion } from "../lib/server-version.mjs";

const share = (value) => ({ LOOM_RECALL_HOLDOUT: value });
const heldOut = (value, ids) => ids.filter((id) => recallArm(share(value), id) === "holdout");

test("the holdout is the share of sessions it names, and a larger share keeps a smaller one's sessions", () => {
  const ids = Array.from({ length: 10_000 }, (_, i) => `session-${i}`);
  const ten = heldOut("10", ids);
  assert.ok(ten.length >= 900 && ten.length <= 1100, `${ten.length} of 10,000 at 10`);
  assert.deepEqual(heldOut("20", ten), ten);
  assert.deepEqual([heldOut("0", ids).length, heldOut("100", ids).length], [0, ids.length]);
});

test("the same session keeps its place at the holdout boundary", () => {
  assert.equal(recallArm(share("30.96"), "session-1"), "on");
  assert.equal(recallArm(share("30.97"), "session-1"), "holdout");
});

test("a share outside 0 to 100 is the nearest one, and no number is none", () => {
  for (const [value, expected] of [
    [undefined, 0],
    ["", 0],
    ["abc", 0],
    ["-5", 0],
    ["250", 100],
    ["12.5", 12.5],
  ]) {
    assert.equal(holdoutShare(share(value)), expected, String(value));
  }
  // Without an id nothing says which session asks.
  for (const id of ["", undefined]) assert.equal(recallArm(share("100"), id), "on");
  assert.equal(
    holdoutLine(share("10")),
    "Loom: this session gets no recalled memory (holdout, LOOM_RECALL_HOLDOUT=10). Loom tools still answer.",
  );
});

test("the labels name the plugin's version, the recall's mode and the arm", () => {
  assert.match(pluginVersion(), /^\d+\.\d+\.\d+$/);
  for (const [env, mode, arm] of [
    [{}, "first", "on"],
    [{ LOOM_PROMPT_RECALL: "on", ...share("100") }, "on", "holdout"],
    [{ LOOM_PROMPT_CONTEXT: "off" }, "off", "on"],
    // A mode without the memory plane recalls nothing.
    [{ LOOM_MODE: "code", LOOM_PROMPT_RECALL: "on" }, "off", "on"],
  ]) {
    assert.deepEqual(recallLabels(env, "s1"), {
      plugin_version: pluginVersion(),
      recall_mode: mode,
      recall_arm: arm,
    });
  }
});
