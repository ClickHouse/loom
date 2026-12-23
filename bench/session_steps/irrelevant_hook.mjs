#!/usr/bin/env node
// The arm `irrelevant` of run.py: what a hook of the plugin prints goes through here, and prose
// about gardening, as long as the real text, takes the place of every recalled-data block's
// body. The line above the block, its tags and its guard stay. So the arm pays for the hook's
// time and characters, and gets no memory. The length of each replaced text goes to stderr,
// which the client shows to no model and run.py checks against what the session got.
//
//   node <hook script> [its arguments] | node irrelevant_hook.mjs
import fs from "node:fs";

const PROSE = fs.readFileSync(new URL("irrelevant.txt", import.meta.url), "utf8");
const BLOCK = /(<loom-recalled-data id="(\w+)">\n.*\n)([^]*?)(?=\n<\/loom-recalled-data id="\2">)/g;

function irrelevant(text) {
  return text.replace(BLOCK, (_, open, id, body) => {
    console.error(`irrelevant: ${body.length}`);
    return open + PROSE.repeat(Math.ceil(body.length / PROSE.length)).slice(0, body.length);
  });
}

const printed = fs.readFileSync(0, "utf8");
let answer = null;
try {
  answer = JSON.parse(printed);
} catch {
  /* plain text, which is the context itself, or nothing */
}
const added = answer?.hookSpecificOutput;
if (added?.additionalContext) added.additionalContext = irrelevant(added.additionalContext);
process.stdout.write(answer ? JSON.stringify(answer) : irrelevant(printed));
