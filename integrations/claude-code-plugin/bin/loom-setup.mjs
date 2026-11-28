#!/usr/bin/env node
// Sets Loom up in the repository it is run from: writes the instruction block
// for the install's mode into CLAUDE.md (AGENTS.md under Codex), between
// markers, creating the file when there is none. A second run changes
// nothing; a run after the mode or the block's wording changed replaces the
// block in place; nothing outside the markers is touched.
//
//   node loom-setup.mjs            write or update the block
//   node loom-setup.mjs --remove   take the block out again
//
// The mode is the install's (LOOM_MODE, else the plugin's `mode` option as
// the last session saved it, else `both`). No server is called.
import { applyInstructions, setupMode } from "../lib/agent-instructions.mjs";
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
if (args.some((a) => a !== "--remove")) {
  process.stderr.write("usage: loom-setup.mjs [--remove]\n");
  process.exitCode = 2;
} else {
  const mode = setupMode(process.env, installMode());
  try {
    const { file, action } = applyInstructions(gitToplevel(process.cwd()) || process.cwd(), {
      client: entryIsFixed() ? "codex" : "claude-code",
      mode,
      remove: args.includes("--remove"),
    });
    process.stdout.write(
      `loom: ${SAID[action]} ${file}${action === "written" || action === "updated" ? ` (mode ${mode})` : ""}\n`,
    );
  } catch (e) {
    process.stderr.write(`loom: could not change the instruction file: ${e.message}\n`);
    process.exitCode = 1;
  }
}
