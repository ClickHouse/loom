// The code hook's line thresholds and the one notice a session gets when a
// checkout is not in the index (lib/code-shunt.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { DEFAULT_MAX_LINES, DEFAULT_READ_CAP, shuntLimits, skipNoticeText } from "../lib/code-shunt.mjs";

test("a missing or bad setting leaves the measured defaults", () => {
  assert.deepEqual(shuntLimits({}, {}), {
    maxLines: DEFAULT_MAX_LINES,
    readWindow: DEFAULT_READ_CAP,
    maxLinesFrom: "default",
    readWindowFrom: "default",
  });
  const bad = shuntLimits({ LOOM_SHUNT_MAX_LINES: "lots", LOOM_SHUNT_READ_CAP: "-1" }, {});
  assert.equal(bad.maxLines, DEFAULT_MAX_LINES);
  assert.equal(bad.readWindow, DEFAULT_READ_CAP);
});

test("a boolean or a blank setting leaves the default", () => {
  const blank = shuntLimits({}, { shunt_max_lines: "   ", shunt_read_cap: true });
  assert.equal(blank.maxLines, DEFAULT_MAX_LINES);
  assert.equal(blank.maxLinesFrom, "default");
  assert.equal(shuntLimits({}, { shunt_max_lines: [] }).maxLines, DEFAULT_MAX_LINES);
  assert.equal(blank.readWindow, DEFAULT_READ_CAP);
  assert.equal(blank.readWindowFrom, "default");
  const skipped = shuntLimits({ LOOM_SHUNT_MAX_LINES: false, LOOM_SHUNT_READ_CAP: " " }, { shunt_max_lines: 10 });
  assert.equal(skipped.maxLines, 10);
  assert.equal(skipped.maxLinesFrom, "config");
  assert.equal(skipped.readWindow, DEFAULT_READ_CAP);
});

test("the environment wins over the config file, and the file wins over the default", () => {
  const fromFile = shuntLimits({}, { shunt_max_lines: 200, shunt_read_cap: 40 });
  assert.equal(fromFile.maxLines, 200);
  assert.equal(fromFile.readWindow, 40);
  assert.equal(fromFile.maxLinesFrom, "config");
  const fromEnv = shuntLimits(
    { LOOM_SHUNT_MAX_LINES: "1200", LOOM_SHUNT_READ_CAP: "0" },
    { shunt_max_lines: 200, shunt_read_cap: 40 },
  );
  assert.equal(fromEnv.maxLines, 1200);
  assert.equal(fromEnv.readWindow, 0);
  assert.equal(fromEnv.maxLinesFrom, "env");
  assert.equal(fromEnv.readWindowFrom, "env");
});

test("large environment limits still take precedence over saved values", () => {
  const limits = shuntLimits(
    { LOOM_SHUNT_MAX_LINES: "1000000", LOOM_SHUNT_READ_CAP: "200000" },
    { shunt_max_lines: 200, shunt_read_cap: 40 },
  );
  assert.deepEqual(limits, { maxLines: 1000000, readWindow: 200000, maxLinesFrom: "env", readWindowFrom: "env" });
});

test("a definite miss names the checkout and an unanswered lookup says nothing", () => {
  assert.equal(skipNoticeText("unanswered", { repo: "acme/app" }), "");
  assert.match(skipNoticeText("not_indexed", { repo: "acme/app" }), /acme\/app is not in this Loom's code index/);
  assert.match(skipNoticeText("not_indexed", { repo: "acme/app" }), /Repositories → Add repository/);
  assert.match(skipNoticeText("no_remote"), /no git remote/);
});
