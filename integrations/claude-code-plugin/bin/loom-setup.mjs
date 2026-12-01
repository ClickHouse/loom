#!/usr/bin/env node
// Sets Loom up in the repository it is run from: writes the instruction block
// into CLAUDE.md (AGENTS.md under Codex, and where Claude Code reads that
// file for want of a CLAUDE.md), between markers, creating the file when
// there is none. A second run changes nothing; a run after the block's
// wording changed replaces the block in place; nothing outside the markers is
// touched. A CLAUDE.md that holds only the block beside the repository's
// AGENTS.md is deleted and the block goes into the AGENTS.md, where Claude
// Code then reads it: it reads AGENTS.md only where it finds no CLAUDE.md.
//
//   node loom-setup.mjs            write or update the block
//   node loom-setup.mjs --remove   take the block out again
//
// The block names a code tool, so nothing is written for an install in
// memory mode (the plugin's `mode` option as the last session saved it, else
// LOOM_MODE) or in a checkout a session found unindexed. Its text follows the
// prompt's code pointers (the `prompt_pack` option as the last session saved
// it, else LOOM_PROMPT_PACK): a run after it changed replaces the block. The
// `prompt_context` option does not change the text. No server is called.
import { applyInstructions, noBlockReason, setupMode, setupPointers } from "../lib/agent-instructions.mjs";
import { gitToplevel } from "../lib/loom-client.mjs";
import { entryIsFixed, installMode, installPointers } from "../lib/plugin-options.mjs";

const SAID = {
  written: "wrote the Loom block to",
  updated: "updated the Loom block in",
  unchanged: "the Loom block is already current in",
  moved:
    "deleted the CLAUDE.md that held only the Loom block, which kept Claude Code from reading " +
    "the repository's own instructions; the block is in",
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
  process.stdout.write(`loom: ${reason}: nothing written\n`);
} else {
  try {
    const { file, action } = applyInstructions(root, {
      client: entryIsFixed() ? "codex" : "claude-code",
      remove,
      pointers: setupPointers(process.env, installPointers()),
    });
    process.stdout.write(`loom: ${SAID[action]} ${file}\n`);
  } catch (e) {
    process.stderr.write(`loom: could not change the instruction file: ${e.message}\n`);
    process.exitCode = 1;
  }
}
