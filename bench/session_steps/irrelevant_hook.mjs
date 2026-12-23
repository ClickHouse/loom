#!/usr/bin/env node
// The arm `irrelevant` of run.py: runs a hook of the plugin and puts prose about gardening, as
// long as the real text, in every recalled-data block that the hook prints. The line above the
// block, its tags and its guard stay. So the arm pays for the hook's time and characters, and
// gets no memory. The length of each replaced text goes to stderr, which the client shows to
// no model and run.py checks against what the session got.
//
//   node irrelevant_hook.mjs <hook script> [its arguments]
import { spawnSync } from "node:child_process";
import fs from "node:fs";

const PROSE = fs.readFileSync(new URL("irrelevant.txt", import.meta.url), "utf8");
const BLOCK = /(<loom-recalled-data id="(\w+)">\n.*\n)([^]*?)(?=\n<\/loom-recalled-data id="\2">)/g;

function irrelevant(text) {
  return text.replace(BLOCK, (_, open, id, body) => {
    console.error(`irrelevant: ${body.length}`);
    return open + PROSE.repeat(Math.ceil(body.length / PROSE.length)).slice(0, body.length);
  });
}

// The hook reads the host's own stdin.
const { status, stdout } = spawnSync(process.execPath, process.argv.slice(2), {
  stdio: ["inherit", "pipe", "inherit"],
  encoding: "utf8",
});
let answer = null;
try {
  answer = JSON.parse(stdout);
} catch {
  /* plain text, which is the context itself, or nothing */
}
const added = answer?.hookSpecificOutput;
if (added?.additionalContext) added.additionalContext = irrelevant(added.additionalContext);
process.stdout.write(answer ? JSON.stringify(answer) : irrelevant(stdout));
process.exitCode = status ?? 1;
