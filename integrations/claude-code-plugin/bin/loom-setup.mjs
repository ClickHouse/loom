#!/usr/bin/env node
// Sets Loom up in the repository it is run from: writes the instruction block
// into CLAUDE.md (AGENTS.md under Codex), between markers, creating the file
// when there is none. A second run changes nothing; a run after the block's
// wording changed replaces the block in place; nothing outside the markers
// is touched.
//
//   node loom-setup.mjs            write or update the block
//   node loom-setup.mjs --remove   take the block out again
//
// The block names a code tool, so nothing is written for an install in
// memory mode (the plugin's `mode` option as the last session saved it, else
// LOOM_MODE) or in a checkout a session found unindexed. No server is called.
import { applyInstructions, noBlockReason, setupMode } from "../lib/agent-instructions.mjs";
import { gitToplevel } from "../lib/loom-client.mjs";
import { entryIsFixed, installMode } from "../lib/plugin-options.mjs";

const SAID = {
  written: "wrote the Loom block to",
  updated: "updated the Loom block in",
  unchanged: "the Loom block is already current in",
  removed: "removed the Loom block from",
  absent: "no Loom block in",
};

const args = process.argv.slice(2);
const remove = args.includes("--remove");
const root = gitToplevel(process.cwd()) || process.cwd();
const reason = remove ? "" : noBlockReason(root, setupMode(process.env, installMode()));
if (args.some((a) => a !== "--remove")) {
  process.stderr.write("usage: loom-setup.mjs [--remove]\n");
  process.exitCode = 2;
} else if (reason) {
  process.stdout.write(`loom: ${reason}, so there is no first call to name: nothing written\n`);
} else {
  try {
    const { file, action } = applyInstructions(root, { client: entryIsFixed() ? "codex" : "claude-code", remove });
    process.stdout.write(`loom: ${SAID[action]} ${file}\n`);
  } catch (e) {
    process.stderr.write(`loom: could not change the instruction file: ${e.message}\n`);
    process.exitCode = 1;
  }
}
