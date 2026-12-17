// What a hook hands its host: every character that is not drawn as its escape.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { escaped, hostAnswer, hostText } from "../lib/host-text.mjs";

// The table that holds the plugin's rule to the server's MCP transport
// (tests/unit/test_plugin_agrees_with_server.py reads the same file): [text, shown] rows.
const TEXT_ROWS = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/hook_text_rows.json", import.meta.url), "utf8"),
).rows;

test("text a hook hands its host shows what is not drawn as an escape and keeps tabs and line ends", () => {
  assert.ok(TEXT_ROWS.length > 25);
  for (const [text, shown] of TEXT_ROWS) assert.equal(hostText(text), shown, JSON.stringify(text));
  // Writing a shown text again changes nothing more.
  for (const [, shown] of TEXT_ROWS) assert.equal(hostText(shown), shown, JSON.stringify(shown));
  // Rows of both kinds: one a hook rewrites, one it leaves as written.
  assert.ok(TEXT_ROWS.some(([text, shown]) => text !== shown));
  assert.ok(TEXT_ROWS.some(([text, shown]) => text === shown && /[^\x20-\x7e]/.test(text)));
  // A shown text is no shorter than the text: nothing is cut.
  for (const [text, shown] of TEXT_ROWS) assert.ok(shown.length >= text.length, JSON.stringify(text));
  assert.equal(escaped("\u202e"), "\\u202e");
  assert.equal(escaped("\t"), "\\u0009");
  assert.equal(escaped("\u{e0049}"), "\\u{e0049}");
});

test("a hook's answer is escaped in every text it holds and not in the tool input it replaces", () => {
  const odd = "a\u200bb\u202e\u{e0049}";
  const shown = "a\\u200bb\\u202e\\u{e0049}";
  const input = { file_path: `src/${odd}.py`, changed_paths: [`docs/${odd}.md`], nested: { note: odd } };
  const answer = {
    systemMessage: `notice ${odd}`,
    decision: "block",
    reason: `reason ${odd}`,
    continue: true,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      additionalContext: `context ${odd}\n\tkept`,
      permissionDecision: "deny",
      permissionDecisionReason: `refused ${odd}`,
      updatedInput: input,
      lines: [`line ${odd}`, 3, null, { deep: odd }],
    },
  };
  const before = JSON.stringify(answer);
  assert.deepEqual(hostAnswer(answer), {
    systemMessage: `notice ${shown}`,
    decision: "block",
    reason: `reason ${shown}`,
    continue: true,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      additionalContext: `context ${shown}\n\tkept`,
      permissionDecision: "deny",
      permissionDecisionReason: `refused ${shown}`,
      updatedInput: input,
      lines: [`line ${shown}`, 3, null, { deep: shown }],
    },
  });
  // The answer handed in is not changed, and an answer written twice is the answer written once.
  assert.equal(JSON.stringify(answer), before);
  assert.deepEqual(hostAnswer(hostAnswer(answer)), hostAnswer(answer));
  for (const none of [null, undefined, 0, false]) assert.equal(hostAnswer(none), none);
});

/** The best time of up to three runs of `read`, in milliseconds, so one pause
 *  of the host fails nothing. */
function bestOfThree(read) {
  let best = Infinity;
  for (let run = 0; run < 3 && best >= 500; run++) {
    const start = performance.now();
    read();
    best = Math.min(best, performance.now() - start);
  }
  return best;
}

test("200,000 characters are read once", () => {
  for (const unit of ["\u200b", "\u{e0049}", "\u001b", "a\u202e", "\\u202e", "a"]) {
    const text = unit.repeat(200_000 / unit.length);
    const shown = [...unit].map((c) => (/[\x20-\x7e]/.test(c) ? c : escaped(c))).join("");
    const best = bestOfThree(() => assert.equal(hostText(text), shown.repeat(200_000 / unit.length)));
    assert.ok(best < 500, `${JSON.stringify(unit)}: the text is read more than once`);
  }
});
